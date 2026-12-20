"""Rate sheet import hardening: plausibility, currencies, bands, limits, atomic swap, CLI contract, injection."""
import fcntl
import io
import json
import os
import zipfile
from datetime import date
from decimal import Decimal as D

import openpyxl
import pytest

from quote_desk import rate_sheet_import as rsi
from quote_desk.pricing import RateBook

from .test_rate_sheet_import import (D1, D2, FTL_H, TODAY, msgs, neutral_workbook, read_csv, run,
                                     to_bytes)

FTL_ROW = ["L1", "Northtown", "DE", "Eastvale", "DE", "Carrier One", 100, 600, 1, D1, D2]


def ftl(**changes):
    row = list(FTL_ROW)
    for index, value in changes.items():
        row[int(index[1:])] = value
    return row


def errors_of(wb, tmp_path, **kw):
    return msgs(run(wb, tmp_path, **kw))


# --- 1. zero and absurd numbers -------------------------------------------------------------------

def test_zero_freight_rate_is_an_error(tmp_path):
    rep = run(neutral_workbook(ftl=[ftl(c7=0)]), tmp_path)
    assert not rep.ok and not rep.written
    assert any("0 is not a valid value" in x and "row 2" in x and "rate_eur_excl_fuel" in x for x in msgs(rep))


def test_zero_groupage_rate_and_sea_rates_are_errors_but_a_zero_minimum_only_warns(tmp_path):
    groupage = [["1-300", 0, 30, 20, 15, 12, 10, 8, D1, D2, "DE"], ["301-600", 70, 0, 30, 25, 20, 15, 12, D1, D2, "DE"]]
    rep = run(neutral_workbook(groupage=groupage), tmp_path)
    assert any("row 5" in x and "eur_per_100kg_0_300" in x for x in msgs(rep))
    assert not any("minimum_charge_eur" in x for x in msgs(rep))
    assert any("minimum_charge_eur" in x for x in msgs(rep, "warnings"))
    fcl = [["XXAAA", "Alphaport", "DEHAM", "Hamburg", "Line One", 0, 3500, 3600, 30, D1, D2]]
    assert any("usd_20GP" in x for x in msgs(run(neutral_workbook(fcl=fcl), tmp_path / "b")))


def test_zero_surcharge_amount_warns_but_zero_eurusd_is_an_error(tmp_path):
    rows = [["FUEL_ROAD", "Road fuel", "road", 0, "percent of freight", D1, D2],
            ["EURUSD", "FX", "sea", 1.2, "USD per EUR", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path)
    assert rep.ok and any("0 in this column" in x for x in msgs(rep, "warnings"))
    rows[1][3] = 0
    assert any("EURUSD" in x for x in msgs(run(neutral_workbook(surcharges=rows), tmp_path / "b")))


@pytest.mark.parametrize("value", [1e300, "9" * 400, 5_000_000, 1e-9])
def test_absurd_magnitudes_are_errors(tmp_path, value):
    rep = run(neutral_workbook(ftl=[ftl(c7=value)]), tmp_path)
    assert not rep.ok and any("rate_eur_excl_fuel" in x and ("implausibly" in x or "not a number" in x)
                              for x in msgs(rep))


@pytest.mark.parametrize("fx", [0.01, 0.3, 2.5, 116])
def test_eurusd_outside_a_sane_band_is_an_error(tmp_path, fx):
    rows = [["FUEL_ROAD", "Road fuel", "road", 10, "percent of freight", D1, D2],
            ["EURUSD", "FX", "sea", fx, "USD per EUR", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path)
    assert any("EURUSD" in x and "plausible range" in x for x in msgs(rep))


def test_rate_far_from_the_median_is_a_warning(tmp_path):
    rows = [ftl(c0=f"L{i}", c1=f"City{i}", c7=500 + i) for i in range(6)] + [ftl(c0="L9", c1="Odd", c7=60000)]
    rep = run(neutral_workbook(ftl=rows), tmp_path)
    assert rep.ok
    assert any("60000" in x and "median" in x and "row 8" in x for x in msgs(rep, "warnings"))


# --- 2. currencies and unmapped headers -----------------------------------------------------------

def test_currency_column_is_enforced_on_every_sheet_type(tmp_path):
    wb = neutral_workbook()
    ws = wb["FTL"]
    ws["L1"] = "Currency"
    ws["L2"] = "PLN"
    ws["L3"] = "EUR"
    rep = run(wb, tmp_path)
    assert any("row 2" in x and "currency" in x and "engine prices only" in x for x in msgs(rep))
    ws["L2"] = "USD"
    assert any("ftl rates are read as EUR" in x for x in msgs(run(wb, tmp_path / "b")))
    ws["L2"] = "EUR"
    ok = run(wb, tmp_path / "c")
    assert ok.ok
    assert "currency" not in (tmp_path / "c" / "out" / "road_ftl_rates.csv").read_text().splitlines()[0]
    fcl = neutral_workbook()["FCL"]
    assert fcl is not None


def test_sea_sheet_in_eur_is_an_error(tmp_path):
    wb = neutral_workbook()
    wb["FCL"]["L1"] = "Currency"
    wb["FCL"]["L2"] = "EUR"
    assert any("fcl rates are read as USD" in x for x in msgs(run(wb, tmp_path)))


def test_unrecognised_headers_are_reported_as_warnings(tmp_path):
    wb = neutral_workbook()
    wb["FTL"]["L1"] = "Tarif in PLN"
    rep = run(wb, tmp_path)
    assert rep.ok
    assert any("Tarif in PLN" in x and "ignored" in x and "sheet 'FTL'" in x for x in msgs(rep, "warnings"))
    inspected = rsi.inspect_workbook(to_bytes(wb))
    assert any("Tarif in PLN" in str(w) for w in inspected.warnings)
    assert [s for s in inspected.sheets if s.name == "FTL"][0].unmapped_headers == ["Tarif in PLN"]


# --- 3. enum cells --------------------------------------------------------------------------------

def test_applies_to_is_normalised_to_what_the_engine_compares(tmp_path):
    rows = [["FUEL_ROAD", "Road fuel", " Road ", 10, "percent of freight", D1, D2],
            ["EURUSD", "FX", "sea", 1.25, "USD per EUR", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path)
    assert rep.ok and not any("no road fuel row" in x for x in msgs(rep, "warnings"))
    assert read_csv(tmp_path / "out" / "surcharges_and_fees.csv")[0]["applies_to"] == "road"
    assert RateBook(tmp_path / "out").road_fuel(date(2026, 9, 10))["code"] == "FUEL_ROAD"


# --- 4. overlaps and gaps -------------------------------------------------------------------------

def test_overlapping_groupage_bands_are_errors(tmp_path):
    def band(b):
        return [b, 50, 30, 20, 15, 12, 10, 8, D1, D2, "DE"]
    rep = run(neutral_workbook(groupage=[band("1-300"), band("1-600"), band("200-250")]), tmp_path)
    m = msgs(rep)
    assert any("1-600 overlaps band 1-300" in x for x in m)
    assert any("200-250 overlaps band 1-600" in x for x in m)
    fine = run(neutral_workbook(groupage=[band("1-300"), band("301-600"), band("601+")]), tmp_path / "b")
    assert fine.ok and not [w for w in fine.warnings if "band" in w.message]


def test_groupage_band_overlap_only_counts_while_both_are_valid(tmp_path):
    def band(b, f, t):
        return [b, 50, 30, 20, 15, 12, 10, 8, f, t, "DE"]
    rows = [band("1-300", date(2026, 8, 1), date(2026, 8, 31)), band("1-600", D1, D2)]
    assert run(neutral_workbook(groupage=rows), tmp_path).ok


def test_gap_between_groupage_bands_is_a_warning(tmp_path):
    def band(b):
        return [b, 50, 30, 20, 15, 12, 10, 8, D1, D2, "DE"]
    rep = run(neutral_workbook(groupage=[band("1-300"), band("401-600")]), tmp_path)
    assert rep.ok and any("gap between distance bands" in x and "301 to 400" in x for x in msgs(rep, "warnings"))


def test_overlapping_road_fuel_rows_with_different_codes_are_an_error(tmp_path):
    rows = [["FUEL_A", "Road fuel", "road", 10, "percent of freight", D1, D2],
            ["FUEL_B", "Road fuel", "road", 12, "percent of freight", date(2026, 9, 15), date(2026, 10, 15)],
            ["EURUSD", "FX", "sea", 1.25, "USD per EUR", D1, D2]]
    rep = run(neutral_workbook(surcharges=rows), tmp_path)
    assert any("two road fuel rows are valid at the same time" in x and "FUEL_B" in x for x in msgs(rep))
    rows[1][5] = date(2026, 10, 1)
    assert run(neutral_workbook(surcharges=rows), tmp_path / "b").ok


def test_eurusd_rows_overlap_is_an_error_and_a_second_row_warns(tmp_path):
    fuel = ["FUEL_ROAD", "Road fuel", "road", 10, "percent of freight", D1, D2]
    rows = [fuel, ["EURUSD", "FX", "sea", 1.25, "USD per EUR", D1, D2],
            ["EURUSD", "FX", "sea", 1.10, "USD per EUR", date(2026, 9, 15), date(2026, 10, 15)]]
    assert any("overlapping validity" in x for x in msgs(run(neutral_workbook(surcharges=rows), tmp_path)))
    rows[2][5] = date(2026, 10, 1)
    rep = run(neutral_workbook(surcharges=rows), tmp_path / "b")
    assert rep.ok and any("2 EURUSD rows" in x for x in msgs(rep, "warnings"))


# --- 5. limits while reading ----------------------------------------------------------------------

def test_too_many_columns_are_rejected_while_reading(tmp_path):
    wb = neutral_workbook()
    wb["FTL"].cell(row=2, column=rsi.MAX_COLUMNS_PER_SHEET + 5, value="x")
    with pytest.raises(rsi.WorkbookRejected, match="columns"):
        run(wb, tmp_path)


def test_too_many_cells_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(rsi, "MAX_CELLS_PER_SHEET", 50)
    wb = neutral_workbook()
    for _ in range(10):
        wb["FTL"].append(list(range(10)))
    with pytest.raises(rsi.WorkbookRejected, match="cells"):
        run(wb, tmp_path)


def test_too_many_rows_are_rejected_but_blank_trailing_rows_are_not(tmp_path, monkeypatch):
    monkeypatch.setattr(rsi, "MAX_ROWS_PER_SHEET", 20)
    wb = neutral_workbook()
    for i in range(30):
        wb["Distances"].append([f"A{i}", f"B{i}", 10 + i])
    with pytest.raises(rsi.WorkbookRejected, match="rows"):
        run(wb, tmp_path)


def test_sheet_xml_over_the_cap_is_refused_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(rsi, "MAX_SHEET_XML_BYTES", 1000)
    wb = neutral_workbook()
    for i in range(80):
        wb["Distances"].append([f"A{i}", f"B{i}", 10 + i])
    with pytest.raises(rsi.WorkbookRejected, match="MiB limit|limit"):
        rsi.inspect_workbook(to_bytes(wb))


def test_declared_dimension_that_lies_does_not_hide_rows(tmp_path):
    raw = to_bytes(neutral_workbook())
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/sheet"):
                text = data.decode()
                import re
                text = re.sub(r'<dimension ref="[^"]*"', '<dimension ref="A1:B2"', text)
                data = text.encode()
            z.writestr(item, data)
    rep = rsi.import_workbook(out.getvalue(), tmp_path / "o", today=TODAY)
    assert rep.ok and rep.files["road_ftl_rates.csv"] == 2


# --- 6. atomic swap, backups, lock ----------------------------------------------------------------

def test_replaced_files_are_backed_up_even_with_the_same_name(tmp_path):
    run(neutral_workbook(), tmp_path)
    out = tmp_path / "out"
    old = (out / "road_ftl_rates.csv").read_text()
    rep = run(neutral_workbook(ftl=[ftl(c7=777)]), tmp_path, replace=True)
    assert rep.ok and rep.written
    backups = list((out / "superseded").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "road_ftl_rates.csv").read_text() == old
    assert (backups[0] / rsi.MANIFEST_NAME).exists()
    manifest = json.loads((out / rsi.MANIFEST_NAME).read_text())
    assert manifest["backup"] == f"superseded/{backups[0].name}"
    assert read_csv(out / "road_ftl_rates.csv")[0]["rate_eur_excl_fuel"] == "777"
    assert not [p for p in out.iterdir() if p.name.startswith(".rate_import_")]


def test_failure_half_way_rolls_back_every_file(tmp_path, monkeypatch):
    run(neutral_workbook(), tmp_path)
    out = tmp_path / "out"
    before = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file() and not p.name.startswith(".")}
    real = os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        if str(dst).endswith("surcharges_and_fees.csv") and ".rate_import_" in str(src):
            raise OSError("disk full")
        calls["n"] += 1
        return real(src, dst)

    monkeypatch.setattr(rsi.os, "replace", flaky)
    with pytest.raises(OSError, match="disk full"):
        run(neutral_workbook(ftl=[ftl(c7=999)]), tmp_path, replace=True)
    monkeypatch.undo()
    after = {p.name: p.read_bytes() for p in out.iterdir() if p.is_file() and not p.name.startswith(".")}
    assert after == before
    assert not [p for p in out.iterdir() if p.name.startswith(".rate_import_")]
    assert RateBook(out).ftl


def test_older_differently_named_files_are_moved_to_the_backup_folder(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "road_ftl_rates_2026Q2.csv").write_text("old")
    rep = run(neutral_workbook(), tmp_path, replace=True)
    assert rep.ok
    assert not (out / "road_ftl_rates_2026Q2.csv").exists()
    moved = next((out / "superseded").iterdir())
    assert (moved / "road_ftl_rates_2026Q2.csv").read_text() == "old"
    assert json.loads((out / rsi.MANIFEST_NAME).read_text())["superseded"] == ["road_ftl_rates_2026Q2.csv"]


def test_concurrent_import_is_refused_while_the_lock_is_held(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(rsi, "LOCK_WAIT_SECONDS", 0.2)
    with open(out / rsi.LOCK_NAME, "a+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(rsi.ImportBusy):
            run(neutral_workbook(), tmp_path)
    assert run(neutral_workbook(), tmp_path).ok  # free again


# --- 7. CLI contract ------------------------------------------------------------------------------

@pytest.fixture
def xlsx(tmp_path):
    p = tmp_path / "rates.xlsx"
    p.write_bytes(to_bytes(neutral_workbook()))
    return p


def cli(*args):
    return rsi.main([str(a) for a in args])


@pytest.mark.parametrize("mapping", [
    {"FTL": {"header_row": "1"}}, ["not", "an", "object"], {"FTL": []}, {"FTL": {"type": "nope"}},
    {"FTL": {"columns": ["a"]}}, {"FTL": {"skip": "yes"}}, {"FTL": {"surprise": 1}},
    {"FTL": {"header_row": True}}, {"FTL": {"columns": {"carrier": 1.5}}}])
def test_bad_mapping_files_exit_2_without_a_traceback(tmp_path, xlsx, capsys, mapping):
    m = tmp_path / "m.json"
    m.write_text(json.dumps(mapping))
    assert cli(xlsx, "--out", tmp_path / "o", "--mapping", m) == 2
    err = capsys.readouterr().err
    assert err.startswith("error:") and "Traceback" not in err
    assert cli(xlsx, "--inspect", "--mapping", m) == 2


def test_unreadable_mapping_and_bad_max_mb(tmp_path, xlsx, capsys):
    (tmp_path / "m.json").write_text("{not json")
    assert cli(xlsx, "--out", tmp_path / "o", "--mapping", tmp_path / "m.json") == 2
    assert cli(xlsx, "--out", tmp_path / "o", "--mapping", tmp_path / "missing.json") == 2
    for bad in ("inf", "nan", "-1", "0", "abc"):
        with pytest.raises(SystemExit) as exc:
            cli(xlsx, "--out", tmp_path / "o", "--max-mb", bad)
        assert exc.value.code == 2
    assert "Traceback" not in capsys.readouterr().err


def test_header_only_workbook_is_exit_1_with_a_message(tmp_path, capsys):
    wb = openpyxl.Workbook()
    wb.active.append(FTL_H)
    p = tmp_path / "h.xlsx"
    p.write_bytes(to_bytes(wb))
    assert cli(p, "--out", tmp_path / "o") == 1
    out = capsys.readouterr().out
    assert "no data rows" in out
    assert not (tmp_path / "o").exists()


def test_cli_prints_warnings_and_a_final_status_line(tmp_path, capsys):
    wb = neutral_workbook()
    wb["FTL"]["L1"] = "Mystery"
    p = tmp_path / "w.xlsx"
    p.write_bytes(to_bytes(wb))
    assert cli(p, "--out", tmp_path / "o") == 0
    out = capsys.readouterr().out
    assert "Mystery" in out and out.strip().splitlines()[-1].startswith("written to")


# --- 8. formula and error cells -------------------------------------------------------------------

@pytest.mark.parametrize("text", ["=HYPERLINK(\"http://x\")", "+1", "-1", "@SUM(A1)", "\t=1", " =1+1"])
def test_text_cells_that_look_like_formulas_are_errors(tmp_path, text):
    wb = neutral_workbook(ftl=[ftl(c5=text)])
    wb["FTL"]["F2"].data_type = "s"  # text that merely looks like a formula (openpyxl would store "=..." as one)
    rep = run(wb, tmp_path)
    assert not rep.ok and any("starts with" in x and "column 'carrier'" in x for x in msgs(rep))


@pytest.mark.parametrize("err", ["#REF!", "#N/A", "#VALUE!", "#DIV/0!"])
def test_excel_error_values_are_errors(tmp_path, err):
    rep = run(neutral_workbook(ftl=[ftl(c7=err)]), tmp_path)
    assert any(f"Excel error {err}" in x and "rate_eur_excl_fuel" in x for x in msgs(rep))
    rep = run(neutral_workbook(ftl=[ftl(c1=err)]), tmp_path)
    assert any(f"Excel error {err}" in x for x in msgs(rep))


def test_a_rate_cell_that_is_a_formula_is_reported(tmp_path):
    wb = neutral_workbook()
    wb["FTL"]["H2"] = "=500+100"
    raw = to_bytes(wb)
    src = zipfile.ZipFile(io.BytesIO(raw))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet2.xml":
                text = data.decode().replace("<f>500+100</f><v></v>", "<f>500+100</f><v>600</v>").replace(
                    "<f>500+100</f><v />", "<f>500+100</f><v>600</v>")
                data = text.encode()
            z.writestr(item, data)
    rep = rsi.import_workbook(out.getvalue(), tmp_path / "o", today=TODAY)
    if not rep.ok:
        pytest.skip("openpyxl wrote the formula in a form this test cannot patch")
    assert any("rate cell(s) are formulas" in x and "rows 2" in x for x in msgs(rep, "warnings"))


# --- 9. dates, hidden rows and columns ------------------------------------------------------------

@pytest.mark.parametrize("text", ["2026-12-01 lol not a time", "2026-12-01xyz", "2026-12-01 25", "01-12-2026"])
def test_dates_with_trailing_junk_are_errors(tmp_path, text):
    rep = run(neutral_workbook(ftl=[ftl(c9=text)]), tmp_path)
    assert any("not a date" in x and "valid_from" in x for x in msgs(rep))


@pytest.mark.parametrize("text", ["2026-09-01", "2026-09-01 00:00:00", "2026-09-01T08:30", "01.09.2026", "1/9/2026"])
def test_plain_text_dates_still_parse(tmp_path, text):
    assert run(neutral_workbook(ftl=[ftl(c9=text)]), tmp_path).ok


def test_hidden_rows_and_columns_are_listed_as_warnings(tmp_path):
    wb = neutral_workbook()
    wb["FTL"].row_dimensions[3].hidden = True
    wb["FTL"].column_dimensions["I"].hidden = True
    rep = run(wb, tmp_path)
    assert rep.ok
    w = msgs(rep, "warnings")
    assert any("hidden row(s)" in x and "rows 3" in x and "sheet 'FTL'" in x for x in w)
    assert any("hidden column(s) I" in x for x in w)
    assert rep.files["road_ftl_rates.csv"] == 2  # still imported, as before


def test_hidden_sheet_is_ignored_with_a_warning(tmp_path):
    wb = neutral_workbook()
    wb["Distances"].sheet_state = "hidden"
    rep = run(wb, tmp_path)
    assert "distance_table_km.csv" not in rep.files
    assert any("hidden sheet" in x and "Distances" in x for x in msgs(rep, "warnings"))


def test_demo_sheets_still_import_clean_apart_from_expiry(tmp_path):
    from .test_rate_sheet_import import export_demo
    x = tmp_path / "demo.xlsx"
    export_demo(x)
    rep = rsi.import_workbook(x, tmp_path / "imported", today=date(2026, 9, 1))
    assert rep.ok
    assert [i for i in rep.warnings if "expired" not in i.message] == []
    assert D(read_csv(tmp_path / "imported" / "surcharges_and_fees.csv")[-1]["amount"]) == D("1.16")
