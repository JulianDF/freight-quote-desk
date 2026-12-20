"""Extraction plumbing with a fake OpenAI client (no network), and the scorer's ability to fail."""
import json
from types import SimpleNamespace

import pytest

from quote_desk import config
from quote_desk import evaluate
from quote_desk import extract
from quote_desk.schema import Extraction


def _email(eid):
    return extract.load_emails()[eid]


class FakeClient:
    """Returns queued results per model; records every call."""

    def __init__(self, script):
        self.script, self.calls = script, []
        self.responses = SimpleNamespace(parse=self.parse)

    def parse(self, model, **kw):
        self.calls.append(model)
        item = self.script[model].pop(0)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=100)
        if item == "refusal":
            content = [SimpleNamespace(type="refusal", refusal="I can't help with that")]
            return SimpleNamespace(output=[SimpleNamespace(content=content)], output_parsed=None, usage=usage)
        return SimpleNamespace(output=[], output_parsed=Extraction.model_validate(item), usage=usage)


GOOD_E0001 = {"email_id": "x", "kind": "quote_request", "language": "en", "service": "ftl",
              "origin_city": {"value": "Frankfurt", "source": "body", "quote": "60311 Frankfurt"},
              "destination_city": {"value": "Rotterdam", "source": "body", "quote": "Rotterdam (NL)"},
              "pickup_date": {"value": "2026-09-15", "source": "body", "quote": "Ready for pick-up: September 15"}}


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "SEGMENT_MODEL", {})
    monkeypatch.setattr(config, "ESCALATE_ON_FAILURE", True)


def test_good_result_is_used_and_cached():
    client = FakeClient({config.MODEL: [GOOD_E0001]})
    r = extract.extract_email(client, _email("E0001"))
    assert r["final_model"] == config.MODEL and not r["escalated"]
    assert r["extraction"]["email_id"] == "E0001"
    assert r["checks"]["origin_city"]["status"] == "confirmed"
    again = extract.extract_email(FakeClient({}), _email("E0001"))  # served from cache, no call
    assert again["attempts"][0]["cached"] and again["extraction"] == r["extraction"]


def test_invented_quote_escalates_to_fallback():
    bad = json.loads(json.dumps(GOOD_E0001))
    bad["incoterm"] = {"value": "EXW", "source": "body", "quote": "Incoterm: EXW Frankfurt"}
    client = FakeClient({config.MODEL: [bad], config.FALLBACK_MODEL: [GOOD_E0001]})
    r = extract.extract_email(client, _email("E0001"))
    assert client.calls == [config.MODEL, config.FALLBACK_MODEL]
    assert r["escalated"] and r["final_model"] == config.FALLBACK_MODEL
    assert r["attempts"][0]["unconfirmed"] == ["incoterm"]


def test_refusal_is_retried_once_then_escalated():
    client = FakeClient({config.MODEL: ["refusal", "refusal"], config.FALLBACK_MODEL: [GOOD_E0001]})
    r = extract.extract_email(client, _email("E0001"))
    assert client.calls == [config.MODEL, config.MODEL, config.FALLBACK_MODEL]
    assert r["attempts"][0]["retried_after"].startswith("refusal")
    assert r["final_model"] == config.FALLBACK_MODEL


def test_total_failure_lands_in_unreadable():
    client = FakeClient({config.MODEL: ["refusal", "refusal"], config.FALLBACK_MODEL: ["refusal", "refusal"]})
    r = extract.extract_email(client, _email("E0001"))
    assert r["final_model"] is None
    assert r["extraction"]["unreadable_reason"].startswith("AI extraction failed")


def test_segment_routing(monkeypatch):
    monkeypatch.setattr(config, "SEGMENT_MODEL", {"pdf": config.FALLBACK_MODEL})
    assert extract.segment_of(_email("E0005")) == "pdf"
    client = FakeClient({config.FALLBACK_MODEL: [{"email_id": "x", "kind": "quote_request", "language": "en"}]})
    extract.extract_email(client, _email("E0005"))
    assert client.calls == [config.FALLBACK_MODEL]


def test_scanned_page_goes_to_the_model_as_an_image():
    email = _email("E0032")
    from quote_desk.parse import attachment_path, parse_attachment
    atts = [parse_attachment(attachment_path(a)) for a in email["attachments"]]
    content = extract.build_input(email, atts)[0]["content"]
    assert [c["type"] for c in content] == ["input_text", "input_text", "input_text", "input_image"]
    assert content[3]["image_url"].startswith("data:image/png;base64,")


# --- the scorer must be able to fail -----------------------------------------------------------

def _truth(eid):
    return evaluate.load_truth()[eid]


def test_scorer_catches_wrong_and_invented_values():
    gt = _truth("E0001")  # FTL Frankfurt → Rotterdam, 15 Sep, nothing missing
    good = {"kind": "quote_request", "service": "ftl", "origin_city": {"value": "Frankfurt"},
            "destination_city": {"value": "Rotterdam"}, "pickup_date": {"value": "2026-09-15"}}
    assert evaluate.score_request(good, gt)["all_correct"]
    wrong_date = {**good, "pickup_date": {"value": "2026-09-16"}}
    assert not evaluate.score_request(wrong_date, gt)["items"]["pickup_date"][0]
    wrong_service = {**good, "service": "groupage"}
    assert not evaluate.score_request(wrong_service, gt)["all_correct"]


def test_scorer_requires_abstention_on_missing_fields():
    gt = _truth("E0003")  # origin "our warehouse (address as usual)" and pick-up date not stated
    guessed = {"kind": "quote_request", "service": "ftl", "origin_city": {"value": "Padua"},
               "destination_city": {"value": "Stuttgart"}, "pickup_date": {"value": None}}
    items = evaluate.score_request(guessed, gt)["items"]
    assert not items["origin"][0]  # a guessed origin is wrong even though it is the true one
    assert items["pickup_date"][0]


def test_sample_ids_are_fixed_and_held_out():
    ids = evaluate.sample_ids()
    assert ids == evaluate.sample_ids() and len(ids) == 30
    assert all(i in evaluate.HELD_OUT for i in ids)


def test_committed_metrics_reproduce_and_are_consistent():
    """Metrics reproduce from the recorded run, and the figures agree with each other."""
    run = sorted(p for p in config.RUNS_DIR.glob("*_all-v3.json"))[-1]
    fresh = evaluate.metrics(run)
    assert json.loads(evaluate.metrics_path(run).read_text(encoding="utf-8")) == fresh
    for s in fresh["sets"].values():
        ab = s["abstention"]["left_empty_when_stated"]
        wrong = sum(r["n"] - r["k"] for k, r in s["items"].items() if k not in ("kind", "service"))
        assert ab["k"] <= wrong  # a stated value left empty is always also a wrong item
        q = s["queue"]
        assert q["agree"]["n"] == s["emails"] and q["near_threshold_excluded"] == []  # nothing is left out
        assert sum(sum(v.values()) for v in q["confusion"].values()) == s["emails"]


def test_cached_input_tokens_bill_at_the_cached_rate():
    """GPT-6.1 Sol: 4,840 input of which 4,400 cached, 505 output →
    440 × $2 + 4,400 × $0.10 + 505 × $10 per million = $0.00088 + $0.00044 + $0.00505 = $0.00637."""
    usage = {"input_tokens": 4840, "cached_tokens": 4400, "output_tokens": 505}
    assert round(extract._cost("gpt-6.1-sol", usage), 6) == 0.00637
    # older run files have no cached count: priced as if nothing was cached
    assert round(extract._cost("gpt-6-luna", {"input_tokens": 1_000_000, "output_tokens": 0}), 6) == 0.10
    assert config.FALLBACK_MODEL in config.PRICE_PER_M_TOKENS and config.MODEL in config.PRICE_PER_M_TOKENS
