"""The evaluation module must score what the pipeline does today, honestly, and refuse a run that does not
match the inbox. Uses the recorded demo run (and edited copies of it); calls evaluate functions only."""
import copy
import json
import re
from pathlib import Path

import pytest

from quote_desk import config, evaluate

RUN = sorted(config.RUNS_DIR.glob("*_all-v3.json"))[-1]


@pytest.fixture(scope="module")
def run():
    return json.loads(RUN.read_text(encoding="utf-8"))


def _write(tmp_path, run, name="run.json") -> Path:
    p = tmp_path / name
    p.write_text(json.dumps(run), encoding="utf-8")
    return p


def test_checks_are_recomputed_never_read_from_the_run_file(run, tmp_path):
    fresh = evaluate.metrics(RUN)
    assert fresh["run_provenance"]["checks"] == "recomputed"
    bad = copy.deepcopy(run)
    for r in bad["results"]:  # stored checks claiming everything is confirmed, or empty
        r["checks"] = {f: {"status": "confirmed", "matched_source": "body"} for f in r["checks"]}
    bad["results"][0]["checks"] = {}
    p = _write(tmp_path, bad)
    m = evaluate.metrics(p)
    for s in ("held_out", "tuning"):
        assert m["sets"][s] == fresh["sets"][s]  # nothing that is scored depends on the stored checks
    assert m["run_provenance"]["stored_checks_differ_emails"] >= fresh["run_provenance"]["stored_checks_differ_emails"]


def test_unconfirmed_value_counts_in_raw_but_not_in_system():
    gt = evaluate.load_truth()["E0001"]  # FTL Frankfurt → Rotterdam, 15 Sep, nothing missing
    ex = {"kind": "quote_request", "service": "ftl", "origin_city": {"value": "Frankfurt"},
          "destination_city": {"value": "Rotterdam"}, "pickup_date": {"value": "2026-09-15"}}
    checks = {n: {"status": "confirmed"} for n in ("origin_city", "destination_city", "pickup_date")}
    assert evaluate.score_request(ex, gt, checks)["all_correct"]
    checks["pickup_date"] = {"status": "unconfirmed", "reason": "value not found in the quote"}
    assert evaluate.score_request(ex, gt)["all_correct"]  # raw: the model was right
    system = evaluate.score_request(ex, gt, checks)
    assert not system["all_correct"] and not system["items"]["pickup_date"][0]  # not delivered


def test_service_is_inferred_from_confirmed_values_only():
    gt = evaluate.load_truth()["E0001"]
    ex = {"kind": "quote_request", "gross_weight_kg": {"value": 9000}, "origin_city": {"value": "Frankfurt"}}
    checks = {"gross_weight_kg": {"status": "unconfirmed"}, "origin_city": {"status": "confirmed"}}
    raw, _ = evaluate.infer_service(ex)
    system, _ = evaluate.infer_service(evaluate.system_view(ex, checks))
    assert raw == "ftl" and system is None


def test_dangerous_goods_are_reported_with_recall_and_precision_apart(run):
    for s in evaluate.metrics(RUN)["sets"].values():
        dg = s["dangerous_goods"]
        assert dg["n_labelled_dg"] == dg["system"]["flagged_recall"]["n"] and dg["n_labelled_dg"] < 15
        assert dg["n_not_dg"] == dg["system"]["false_alarms"]["n"]
        assert s["items"]["dg_details"]["n"] == dg["n_labelled_dg"]  # no trivially true negatives in the item table
    # a false alarm lowers precision, a miss lowers recall
    rows = {"a": {"items": {"dg_details": (True, (True, "UN1", "3"), None)}},
            "b": {"items": {"dg_details": (False, (None, None, None), None)}},
            "c": {"items": {"dg_details": (False, True, "not DG")}},
            "d": {"items": {"dg_details": (True, None, "not DG")}}}
    rep = evaluate._dg_report(rows, list(rows), "items")
    assert (rep["flagged_recall"]["k"], rep["flagged_recall"]["n"]) == (1, 2)
    assert (rep["false_alarms"]["k"], rep["false_alarms"]["n"]) == (1, 2)
    assert (rep["flag_precision"]["k"], rep["flag_precision"]["n"]) == (1, 2)


def test_queue_figure_counts_every_email_and_the_near_band_is_symmetric():
    for s in evaluate.metrics(RUN)["sets"].values():
        q = s["queue"]
        assert q["agree"]["n"] == s["emails"] and q["near_threshold_excluded"] == []
        nt = q["near_threshold"]
        assert nt["agree"] + nt["disagree"] == len(nt["emails"])
        assert q["agree_outside_near_band"]["n"] == s["emails"] - len(nt["emails"])
        assert q["agree"]["k"] - nt["agree"] == q["agree_outside_near_band"]["k"]


def test_run_provenance_states_cached_and_new_results(run):
    p = evaluate.metrics(RUN)["run_provenance"]
    assert p["results"] == 300 and p["cached_results"] + p["new_results"] == 300
    assert p["cached_results"] == sum(all(a.get("cached") for a in r["attempts"]) for r in run["results"])
    assert "estimate" in p["cost_latency_note"]


def test_metrics_refuse_a_run_that_does_not_match_the_inbox(run, tmp_path):
    short = copy.deepcopy(run)
    dropped = short["results"].pop(5)["email_id"]
    with pytest.raises(SystemExit) as e:
        evaluate.metrics(_write(tmp_path, short))
    assert dropped in str(e.value) and "one to one" in str(e.value)
    twice = copy.deepcopy(run)
    twice["results"].append(copy.deepcopy(twice["results"][0]))
    with pytest.raises(SystemExit, match="more than once"):
        evaluate.metrics(_write(tmp_path, twice, "twice.json"))
    extra = copy.deepcopy(run)
    extra["results"][0]["email_id"] = "E9999"
    with pytest.raises(SystemExit, match="E9999"):
        evaluate.metrics(_write(tmp_path, extra, "extra.json"))


def test_a_malformed_model_date_does_not_crash_metrics_or_score(run, tmp_path):
    bad = copy.deepcopy(run)
    n = 0
    for r in bad["results"]:
        f = r["extraction"].get("pickup_date")
        if r["extraction"].get("kind") == "quote_request" and f and f.get("value"):
            f["value"] = ["31/02/26", "2026-13-45", "next tuesday", 20260915, "0000-00-00"][n % 5]
            for a in r["attempts"]:
                if a.get("extraction", {}).get("pickup_date"):
                    a["extraction"]["pickup_date"]["value"] = f["value"]
            n += 1
    assert n > 20
    p = _write(tmp_path, bad)
    m = evaluate.metrics(p)
    assert m["sets"]["held_out"]["items"]["pickup_date"]["k"] < m["sets"]["held_out"]["items"]["pickup_date"]["n"]
    assert evaluate.score_run(p)["rows"] and evaluate.score_run(p, model=bad["model"])["rows"]


def test_committed_files_are_not_left_open_by_the_loaders():
    src = Path(evaluate.__file__).read_text(encoding="utf-8")
    assert not re.search(r"(?<!with )\b\w+\.open\(", src.replace("with GROUND_TRUTH.open", "with X.open")
                         .replace("with config.EMAILS_FILE.open", "with X.open"))
