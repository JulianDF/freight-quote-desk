"""Rules on the recorded demo run, chaser/duplicate linking and the service house rule."""
import json
from collections import Counter

import pytest

from quote_desk import config
from quote_desk import render
from quote_desk import rules

RUN = sorted(config.RUNS_DIR.glob("*_all-v3.json"))[-1]


@pytest.fixture(scope="module")
def run():
    return json.loads(RUN.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def links(run):
    emails = render.load_emails()
    return rules.link_emails(emails, {r["email_id"]: r["extraction"] for r in run["results"]})


@pytest.fixture(scope="module")
def data():
    return render.build_from_run(RUN)


def test_every_email_lands_in_exactly_one_bucket(data):
    ids = [r["email"]["email_id"] for r in data["records"]]
    assert len(ids) == len(set(ids)) == 300
    assert all(r["assessment"]["bucket"] in rules.BUCKETS for r in data["records"])
    assert sum(Counter(r["assessment"]["bucket"] for r in data["records"]).values()) == 300


def test_specific_subject_links_across_senders(links):
    assert links["E0048"]["parent"] == "E0015"  # "RE: Quote request Barcelona - Cologne", other sender
    assert links["E0048"]["reason"] == "same subject, different sender: check it is the same customer"
    assert links["E0048"]["different_sender"]


def test_generic_subject_needs_the_same_sender(links):
    assert links["E0228"]["parent"] == "E0188" and links["E0228"]["reason"] == "same sender"
    assert links["E0158"]["parent"] is None  # "RE: Request for quotation" from a sender with no earlier request


def test_quote_number_from_before_the_sample_stays_unlinked(links):
    for cid, ref in (("E0024", "Q2608-18938"), ("E0161", "Q2608-19275"), ("E0214", "Q2608-18885")):
        assert links[cid]["parent"] is None and links[cid]["quote_ref"] == ref


def test_duplicates_link_to_the_original(links):
    assert {c: l["parent"] for c, l in links.items() if l["type"] == "duplicate"} == {
        "E0155": "E0077", "E0216": "E0196", "E0217": "E0137"}


def test_parent_shows_its_followups(data):
    by_id = {r["email"]["email_id"]: r for r in data["records"]}
    assert [f["email_id"] for f in by_id["E0015"]["followups"]] == ["E0048"]
    assert by_id["E0048"]["assessment"]["bucket"] == rules.NOT_REQUEST


def test_thread_subject_and_specificity():
    assert rules.thread_subject("RE: AW: Resending: Quote request Leipzig - Milan") == "quote request leipzig - milan"
    assert rules.is_specific("RE: Quote request Leipzig - Milan")
    assert not rules.is_specific("RE: Request for quotation") and not rules.is_specific("Preisanfrage")


@pytest.mark.parametrize("fields, expected", [
    ({"gross_weight_kg": 15145, "pieces": 18}, "ftl"),
    ({"gross_weight_kg": 668, "pieces": 1}, "groupage"),
    ({"gross_weight_kg": 6000, "pieces": 14}, "groupage"),  # thresholds are "above"
    ({"loading_metres": 13.6}, "ftl"),
    ({"port_of_loading": "Shanghai", "volume_cbm": 2.1}, "lcl"),
    ({"origin_city": "Ningbo", "containers": [{"type": "40HC", "count": 1}]}, "fcl"),
    ({"incoterm": "FOB", "gross_weight_kg": 55896}, "lcl"),  # sea-only Incoterm → sea
    ({}, None),
])
def test_service_house_rule(fields, expected):
    ex = {"service": None, **{k: {"value": v} for k, v in fields.items()}}
    assert rules.infer_service(ex)[0] == expected


def test_stated_service_wins():
    assert rules.infer_service({"service": "groupage", "gross_weight_kg": {"value": 20000}}) == ("groupage", None)


def test_incoterm_code():
    assert rules.incoterm_code("FOB Ningbo") == "FOB" and rules.incoterm_code("exw") == "EXW"
    assert rules.incoterm_code("free") is None and rules.incoterm_code(None) is None


# --- linking must not merge different customers ------------------------------------------------------

def _mail(eid, sender, subject, when, **extra):
    return {"email_id": eid, "from_email": sender, "subject": subject, "received_at": when, "body": "", **extra}


def _links(*mails_and_kinds):
    emails = {m["email_id"]: m for m, _ in mails_and_kinds}
    extractions = {m["email_id"]: {"kind": k} for m, k in mails_and_kinds}
    return rules.link_emails(emails, extractions)


def test_another_customers_request_with_the_same_subject_is_not_a_duplicate():
    links = _links((_mail("A", "anna@alpha.example", "Quote request Leipzig - Milan", "2026-09-01 08:00"), "quote_request"),
                   (_mail("B", "bert@beta.example", "Quote request Leipzig - Milan", "2026-09-02 08:00"), "duplicate"))
    assert links["B"]["parent"] is None


def test_a_strangers_reply_does_not_attach_details_to_a_request():
    links = _links((_mail("A", "anna@alpha.example", "Quote request Leipzig - Milan", "2026-09-01 08:00"), "quote_request"),
                   (_mail("B", "x@gmail.com", "RE: Quote request Leipzig - Milan", "2026-09-02 08:00"), "reply"))
    assert links["B"]["parent"] is None


def test_same_company_domain_links_but_free_mail_does_not():
    links = _links((_mail("A", "anna@alpha.example", "Quote request", "2026-09-01 08:00"), "quote_request"),
                   (_mail("B", "bert@alpha.example", "RE: Quote request", "2026-09-02 08:00"), "chaser"))
    assert links["B"]["parent"] == "A" and links["B"]["reason"] == "same subject, same company domain"
    links = _links((_mail("A", "anna@gmail.com", "Quote request", "2026-09-01 08:00"), "quote_request"),
                   (_mail("B", "bert@gmail.com", "RE: Quote request", "2026-09-02 08:00"), "chaser"))
    assert links["B"]["parent"] is None


def test_links_only_within_the_time_window():
    links = _links((_mail("A", "anna@alpha.example", "Quote request", "2026-01-01 08:00"), "quote_request"),
                   (_mail("B", "anna@alpha.example", "RE: Quote request", "2026-09-02 08:00"), "chaser"))
    assert links["B"]["parent"] is None


def test_our_own_quote_ref_links_to_the_request():
    chaser = _mail("B", "anna@alpha.example", "Status?", "2026-09-05 08:00", body="Any news on Q-R00007?")
    links = _links((_mail("R00007", "anna@alpha.example", "Transport", "2026-09-01 08:00"), "quote_request"),
                   (chaser, "chaser"))
    assert links["B"]["parent"] == "R00007" and links["B"]["quote_ref"] == "Q-R00007"
    assert "cites our quote Q-R00007" in links["B"]["reason"]


def test_in_reply_to_header_wins():
    parent = _mail("A", "anna@alpha.example", "Transport", "2026-09-01 08:00", message_id="<m1@alpha.example>")
    other = _mail("C", "anna@alpha.example", "Status", "2026-09-03 08:00")
    child = _mail("B", "anna@alpha.example", "RE: Status", "2026-09-05 08:00", in_reply_to="<m1@alpha.example>")
    links = _links((parent, "quote_request"), (other, "quote_request"), (child, "chaser"))
    assert links["B"]["parent"] == "A" and links["B"]["reason"].startswith("In-Reply-To")


def test_incoterm_synonyms():
    assert rules.incoterm_code("Ex Works") == "EXW" and rules.incoterm_code("ab Werk") == "EXW"
    assert rules.incoterm_code("Franco Fabbrica") == "EXW"
