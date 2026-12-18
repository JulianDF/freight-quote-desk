"""Accuracy of an extraction run on the bundled synthetic demo set. The ONLY module that reads the
expected labels (`ground_truth.jsonl` in the data folder; a test enforces it).

The labels describe the true shipment, including values the email never states, so only the
fields each service requires (pricing_rules.md §1) are scored:
- a required field the label lists as missing must come back empty (correct abstention);
- any other required field must match the label (weights and volumes within 2%).
Service and "is a quote request" are scored too. The extraction instructions were adjusted on
E0001–E0150 ("tuning" in the metrics file); E0151–E0300 were not used for adjustment ("held_out")
and give the fixed 30-email sample check and the headline figures. Optional tool: the server does
not use it.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
from pathlib import Path

from quote_desk import config
from quote_desk.pricing import default_book
from quote_desk.rules import incoterm_code, infer_service, volume_from_dimensions

GROUND_TRUTH = config.DATA_DIR / "ground_truth.jsonl"
TUNING = [f"E{i:04d}" for i in range(1, 151)]
HELD_OUT = [f"E{i:04d}" for i in range(151, 301)]
SAMPLE_SEED, SAMPLE_SIZE, SAMPLE_TARGET = 20260928, 30, 0.95
TOLERANCE = 0.02

MISSING_TO_ITEM = {"origin_location": "origin", "destination_location": "destination",
                   "pickup_date": "pickup_date", "weight": "gross_weight", "dimensions": "dims_or_volume",
                   "volume": "volume", "incoterm": "incoterm", "container_type": "containers",
                   "un_number": "dg_details"}
REQUIRED = {"groupage": ["origin", "destination", "pickup_date", "pieces", "dims_or_volume", "gross_weight"],
            "ftl": ["origin", "destination", "pickup_date"],
            "fcl": ["origin", "destination", "containers", "incoterm", "pickup_date", "gross_weight"],
            "lcl": ["origin", "destination", "volume", "gross_weight", "incoterm", "pickup_date"]}


def load_truth() -> dict[str, dict]:
    with GROUND_TRUTH.open(encoding="utf-8") as f:
        return {r["email_id"]: r for r in map(json.loads, f)}


def sample_ids(truth: dict | None = None) -> list[str]:
    """30 quote requests from the held-out set (not duplicates), drawn with a fixed seed."""
    truth = truth or load_truth()
    pool = [i for i in HELD_OUT if truth[i]["is_quote_request"] and truth[i]["expected_queue"] != "duplicate"]
    return sorted(random.Random(SAMPLE_SEED).sample(pool, SAMPLE_SIZE))


def _v(ex: dict, name: str):
    return (ex.get(name) or {}).get("value")


def _city(x) -> str | None:
    return default_book().city(x).casefold() if x else None


def _close(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) <= TOLERANCE * max(abs(float(b)), 1e-9)


def _volume(ex: dict):
    if _v(ex, "volume_cbm") is not None:
        return _v(ex, "volume_cbm")
    dims = _v(ex, "dimensions")
    return float(volume_from_dimensions(dims)) if dims else None


def score_request(ex: dict, gt: dict) -> dict:
    """Per required item: {item: (ok, got, expected)} plus overall."""
    s = gt["shipment"]
    service = s["service"].lower()
    missing = {MISSING_TO_ITEM.get(m, m) for m in gt["missing_fields"]}
    book = default_book()
    items = {}

    def check(item, got, expected, ok):
        if item in missing:
            items[item] = (got in (None, [], ""), got, None)
        else:
            items[item] = (ok, got, expected)

    items["kind"] = (ex.get("kind") == "quote_request", ex.get("kind"), "quote_request")
    effective, _ = infer_service(ex)  # stated by the model, or decided by the house rule
    items["service"] = (effective == service, effective, service)
    if gt["expected_queue"] == "unreadable":
        items["unreadable"] = (bool(ex.get("unreadable_reason")), ex.get("unreadable_reason"), "a reason")
    else:
        for item in REQUIRED[service]:
            if item == "origin":
                if service in ("fcl", "lcl"):
                    got = _v(ex, "port_of_loading") or _v(ex, "origin_city")
                    ok = got is not None and (book.port_code(got) == s["pol"] or _city(got) == _city(s["origin"]))
                else:
                    got = _v(ex, "origin_city")
                    ok = _city(got) == _city(s["origin"])
                check(item, got, s["origin"], ok)
            elif item == "destination":
                got = _v(ex, "destination_city")
                check(item, got, s["destination"], _city(got) == _city(s["destination"]))
            elif item == "pickup_date":
                got = _v(ex, "pickup_date")
                check(item, got, s["ready_date"], got == s["ready_date"])
            elif item == "pieces":
                got = _v(ex, "pieces")
                check(item, got, s["pieces"], got == s["pieces"])
            elif item in ("dims_or_volume", "volume"):
                got = _volume(ex)
                check(item, got, s["volume_cbm"], _close(got, s["volume_cbm"]))
            elif item == "gross_weight":
                got = _v(ex, "gross_weight_kg")
                check(item, got, s["weight_kg"], _close(got, s["weight_kg"]))
            elif item == "containers":
                got = _v(ex, "containers")
                want = [{"type": s["container_type"], "count": s["container_count"]}]
                check(item, got, want, got == want)
            elif item == "incoterm":
                got = _v(ex, "incoterm")
                check(item, got, s["incoterm"], incoterm_code(got) == s["incoterm"].upper())
    if s.get("hazardous"):
        got = (_v(ex, "dangerous_goods"), _v(ex, "un_number"), _v(ex, "adr_class"))
        un = (got[1] or "").upper().replace(" ", "")
        un = un if un.startswith("UN") or not un else "UN" + un
        if "dg_details" in missing:
            items["dg_details"] = (got[0] is True and got[1] is None, got, "DG, UN number not stated")
        else:
            items["dg_details"] = (got[0] is True and un == s["un"].upper() and str(got[2]) == str(s["adr_class"]),
                                   got, (True, s["un"], s["adr_class"]))
    else:
        items["dg_details"] = (_v(ex, "dangerous_goods") is not True, _v(ex, "dangerous_goods"), "not DG")
    return {"items": items, "all_correct": all(ok for ok, _, _ in items.values())}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def score_run(run_file: Path, ids: list[str] | None = None, model: str | None = None) -> dict:
    """Score one extraction run. model=None scores the final result; a model name scores that model's attempt."""
    run = json.loads(Path(run_file).read_text(encoding="utf-8"))
    truth = load_truth()
    rows = []
    for r in run["results"]:
        if ids and r["email_id"] not in ids:
            continue
        gt = truth[r["email_id"]]
        if model:
            att = next((a for a in r["attempts"] if a["model"] == model), None)
            ex = att["extraction"] if att and att["ok"] else {}
            unconfirmed = att.get("unconfirmed", []) if att else []
        else:
            ex, unconfirmed = r["extraction"], [f for f, c in r["checks"].items() if c["status"] == "unconfirmed"]
        if gt["expected_queue"] == "unreadable":
            ok = bool(ex.get("unreadable_reason"))
            sc = {"items": {"unreadable": (ok, ex.get("unreadable_reason"), "a reason")}, "all_correct": ok}
        elif gt["is_quote_request"] and gt["shipment"] and gt["expected_queue"] != "duplicate":
            sc = score_request(ex, gt)
        else:
            sc = {"items": {"kind": (ex.get("kind") != "quote_request", ex.get("kind"), "not a quote request")},
                  "all_correct": ex.get("kind") != "quote_request"}
        rows.append({"email_id": r["email_id"], "language": gt["language"],
                     "location": gt.get("information_location"), "unconfirmed": unconfirmed, **sc})
    return {"rows": rows}


def report_sample(run_file: Path, model: str | None = None) -> bool:
    """model: the attempt to score; default the run's own first model (recorded in the run file)."""
    if model is None:
        model = json.loads(Path(run_file).read_text(encoding="utf-8")).get("model") or config.MODEL
    ids = sample_ids()
    res = score_run(run_file, ids, model)
    rows = res["rows"]
    if len(rows) != len(ids):
        raise SystemExit(f"run covers {len(rows)} of the {len(ids)} sample emails")
    k = sum(r["all_correct"] for r in rows)
    n = len(rows)
    lo, hi = wilson(k, n)
    unconfirmed = [(r["email_id"], r["unconfirmed"]) for r in rows if r["unconfirmed"]]
    passed = k / n >= SAMPLE_TARGET and not unconfirmed
    print(f"Sample check · model {model} · {n} quote requests from the held-out set")
    print(f"  all required fields correct: {k}/{n} = {k / n:.1%} (95% range {lo:.0%}–{hi:.0%}); target ≥ {SAMPLE_TARGET:.0%}")
    print(f"  values failing the quote check: {sum(len(u) for _, u in unconfirmed)} in {len(unconfirmed)} emails")
    field_totals = {}
    for r in rows:
        for item, (ok, _, _) in r["items"].items():
            t = field_totals.setdefault(item, [0, 0])
            t[0] += ok
            t[1] += 1
    print("  by item: " + ", ".join(f"{i} {a}/{b}" for i, (a, b) in sorted(field_totals.items())))
    for seg_key in ("language", "location"):
        seg = {}
        for r in rows:
            t = seg.setdefault(r[seg_key], [0, 0])
            t[0] += r["all_correct"]
            t[1] += 1
        print(f"  by {seg_key}: " + ", ".join(f"{s} {a}/{b}" for s, (a, b) in sorted(seg.items(), key=str)))
    for r in rows:
        bad = {i: (got, exp) for i, (ok, got, exp) in r["items"].items() if not ok}
        if bad or r["unconfirmed"]:
            print(f"  ✗ {r['email_id']} ({r['language']}, {r['location']}): "
                  + "; ".join(f"{i}: got {g!r}, expected {e!r}" for i, (g, e) in bad.items())
                  + (f" · unconfirmed {r['unconfirmed']}" if r["unconfirmed"] else ""))
    print("  SAMPLE CHECK " + ("PASSED" if passed else "FAILED"))
    return passed


def report(run_file: Path, model: str | None = None):
    rows = score_run(run_file, None, model)["rows"]
    k = sum(r["all_correct"] for r in rows)
    print(f"{len(rows)} emails · all scored items correct {k}/{len(rows)}")
    for r in rows:
        bad = {i: (got, exp) for i, (ok, got, exp) in r["items"].items() if not ok}
        if bad or r["unconfirmed"]:
            print(f"  ✗ {r['email_id']} ({r['language']}, {r['location']}): "
                  + "; ".join(f"{i}: got {g!r}, expected {e!r}" for i, (g, e) in bad.items())
                  + (f" · unconfirmed {r['unconfirmed']}" if r["unconfirmed"] else ""))


# --- full metrics for the accuracy summary (offline page) --------------------------------------------------

QUEUE_OF_BUCKET = {"ready": "ready_to_approve", "missing_info": "missing_information",
                   "senior_review": "senior_review", "unreadable": "unreadable",
                   "not_request": "not_a_quote_request"}
LINK_LABEL = re.compile(r"link to open request (E\d{4}|Q\d{4}-\d+)")
NEAR_THRESHOLD = (9000, 11000)  # EUR band around the 10,000 senior-review threshold


def _rate(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None, "lo": round(lo, 4), "hi": round(hi, 4)}


def _assess_run(run: dict) -> dict:
    """email_id → Assessment, through the same parse → citation check → link → rules path as the page."""
    from quote_desk import citations
    from quote_desk import rules
    from quote_desk.parse import attachment_path, parse_attachment
    emails = {e["email_id"]: e for e in map(json.loads, config.EMAILS_FILE.open(encoding="utf-8"))}
    extractions = {r["email_id"]: r["extraction"] for r in run["results"]}
    links = rules.link_emails(emails, extractions)
    out = {}
    for eid, ex in extractions.items():
        email = emails[eid]
        atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
        out[eid] = rules.assess(ex, citations.check(ex, email, atts), email, atts, links.get(eid))
    return out


def _queue_of(a) -> str:
    if a.link and a.link["type"] == "duplicate":
        return "duplicate"
    return QUEUE_OF_BUCKET[a.bucket]


def metrics(run_file: Path) -> dict:
    """Aggregates only (no labels), per set: held_out (headline figures) and tuning (the set the
    instructions were adjusted on)."""
    run = json.loads(Path(run_file).read_text(encoding="utf-8"))
    truth = load_truth()
    assessments = _assess_run(run)
    rows = {r["email_id"]: r for r in score_run(run_file)["rows"]}
    results = {r["email_id"]: r for r in run["results"]}
    out = {"run": Path(run_file).name, "prompt_version": run["prompt_version"], "model": run["model"],
           "reasoning_effort": run["reasoning_effort"], "sets": {}}
    for set_name, ids in (("held_out", HELD_OUT), ("tuning", TUNING)):
        req = [i for i in ids if truth[i]["is_quote_request"] and truth[i]["shipment"]
               and truth[i]["expected_queue"] not in ("duplicate", "unreadable")]
        s = {"emails": len(ids), "requests": len(req)}
        s["requests_all_correct"] = _rate(sum(rows[i]["all_correct"] for i in req), len(req))
        items = {}
        for i in req:
            for item, (ok, _, _) in rows[i]["items"].items():
                t = items.setdefault(item, [0, 0])
                t[0] += ok
                t[1] += 1
        s["items"] = {k: _rate(*v) for k, v in sorted(items.items())}
        for split, key in (("by_language", lambda i: truth[i]["language"]),
                           ("by_attachment", lambda i: truth[i].get("information_location") or "none"),
                           ("by_dangerous_goods", lambda i: "DG" if truth[i]["shipment"].get("hazardous") else "not DG")):
            groups = {}
            for i in req:
                t = groups.setdefault(key(i), [0, 0])
                t[0] += rows[i]["all_correct"]
                t[1] += 1
            s[split] = {g: _rate(*v) for g, v in sorted(groups.items())}

        # abstention: required items the label says are missing vs stated
        abstain_ok = abstain_n = empty_wrong = stated_n = 0
        for i in req:
            missing = {MISSING_TO_ITEM.get(m, m) for m in truth[i]["missing_fields"]}
            for item, (ok, got, _) in rows[i]["items"].items():
                if item in ("kind", "service") or (item == "dg_details" and not truth[i]["shipment"].get("hazardous")):
                    continue  # nothing is stated for these: "not DG" is the absence of a value
                if item in missing:
                    abstain_n += 1
                    abstain_ok += ok
                else:
                    stated_n += 1
                    empty_wrong += (not ok) and got in (None, [], "", (None, None, None))
        s["abstention"] = {"left_empty_when_missing": _rate(abstain_ok, abstain_n),
                           "left_empty_when_stated": _rate(empty_wrong, stated_n)}

        # citation check on every stated value of the final extraction
        stated = unconfirmed = 0
        for i in ids:
            for c in results[i]["checks"].values():
                if c["status"] != "absent":
                    stated += 1
                    unconfirmed += c["status"] == "unconfirmed"
        s["citation_unconfirmed"] = _rate(unconfirmed, stated)
        s["unreadable_detected"] = _rate(sum(rows[i]["all_correct"] for i in ids
                                             if truth[i]["expected_queue"] == "unreadable"),
                                         sum(1 for i in ids if truth[i]["expected_queue"] == "unreadable"))

        # queue: bucket against the label; disagreements near EUR 10,000 reported apart
        agree, near, confusion, disagreements = 0, [], {}, []
        for i in ids:
            a, want = assessments[i], truth[i]["expected_queue"]
            ours = _queue_of(a)
            confusion.setdefault(want, {}).setdefault(ours, 0)
            confusion[want][ours] += 1
            if ours == want:
                agree += 1
                continue
            price = float(a.draft.price_eur) if a.draft and a.draft.price_eur is not None else None
            about_threshold = ("quote_value_over_10000_eur" in truth[i]["senior_review_reasons"]
                               or any("above EUR 10,000" in r for r in a.senior_reasons))
            if about_threshold and price is not None and NEAR_THRESHOLD[0] <= price <= NEAR_THRESHOLD[1]:
                near.append({"email_id": i, "ours": ours, "expected": want, "price_eur": price})
            else:
                disagreements.append({"email_id": i, "ours": ours, "expected": want, "rule": a.rule})
        n_scored = len(ids) - len(near)
        s["queue"] = {"agree": _rate(agree, n_scored), "near_threshold_excluded": near,
                      "disagreements": disagreements, "confusion": confusion}

        # linking: duplicates to their original, chasers to the request (or to nothing in the inbox)
        dup_ok = dup_n = ch_ok = ch_n = 0
        for i in ids:
            a, gt = assessments[i], truth[i]
            if gt["duplicate_of"]:
                dup_n += 1
                dup_ok += bool(a.link) and a.link["parent"] == gt["duplicate_of"]
            m = LINK_LABEL.search(gt.get("notes") or "")
            if m and "chaser" in gt["notes"]:
                ch_n += 1
                parent = a.link["parent"] if a.link else None
                ch_ok += (parent == m.group(1)) if m.group(1).startswith("E") else (bool(a.link) and parent is None)
        s["linking"] = {"duplicates": _rate(dup_ok, dup_n), "chasers": _rate(ch_ok, ch_n)}
        s["escalated"] = sum(results[i]["escalated"] for i in ids)
        out["sets"][set_name] = s
    calls = [a for r in run["results"] for a in r["attempts"]]
    per_model = {}
    for a in calls:
        m = per_model.setdefault(a["model"], {"calls": 0, "input_tokens": 0, "cached_tokens": 0,
                                              "output_tokens": 0, "cost_usd": 0.0})
        m["calls"] += 1
        m["input_tokens"] += a["usage"]["input_tokens"]
        m["cached_tokens"] += a["usage"].get("cached_tokens", 0)
        m["output_tokens"] += a["usage"]["output_tokens"]
        # a model without a price makes its total unknown (None), never zero
        m["cost_usd"] = None if m["cost_usd"] is None or a.get("cost_usd") is None else round(m["cost_usd"] + a["cost_usd"], 4)
    out["cost_full_run"] = per_model
    return out


def metrics_path(run_file: Path) -> Path:
    return Path(run_file).with_suffix(".metrics.json")


def write_metrics(run_file: Path) -> Path:
    m = metrics(run_file)
    path = metrics_path(run_file)
    path.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    h = m["sets"]["held_out"]
    r = h["requests_all_correct"]
    q = h["queue"]["agree"]
    print(f"{path}\nheld-out set: requests all-required-correct {r['k']}/{r['n']} ({r['lo']:.0%}–{r['hi']:.0%}) · "
          f"queue {q['k']}/{q['n']} ({q['lo']:.0%}–{q['hi']:.0%}) · near-threshold excluded "
          f"{len(h['queue']['near_threshold_excluded'])} · citation failures {h['citation_unconfirmed']['k']}/"
          f"{h['citation_unconfirmed']['n']} · duplicates {h['linking']['duplicates']['k']}/"
          f"{h['linking']['duplicates']['n']} · chasers {h['linking']['chasers']['k']}/{h['linking']['chasers']['n']}")
    for d in h["queue"]["disagreements"]:
        print(f"  queue ✗ {d['email_id']}: ours {d['ours']}, label {d['expected']} · {d['rule'][:110]}")
    for d in h["queue"]["near_threshold_excluded"]:
        print(f"  near threshold {d['email_id']}: EUR {d['price_eur']:,.0f}, ours {d['ours']}, label {d['expected']}")
    return path


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("sample-ids", help="print the 30 sample email ids")
    mt = sub.add_parser("metrics", help="write <run>.metrics.json for the accuracy summary")
    mt.add_argument("run", type=Path)
    g = sub.add_parser("sample", help="score the fixed 30-email sample on a run")
    g.add_argument("run", type=Path)
    g.add_argument("--model", default=None, help="default: the run's first model")
    s = sub.add_parser("score", help="score any run")
    s.add_argument("run", type=Path)
    s.add_argument("--model", default=None)
    args = ap.parse_args()
    if args.cmd == "sample-ids":
        print("\n".join(sample_ids()))
    elif args.cmd == "metrics":
        write_metrics(args.run)
    elif args.cmd == "sample":
        report_sample(args.run, args.model)
    else:
        report(args.run, args.model)


if __name__ == "__main__":
    main()
