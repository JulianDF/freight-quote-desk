"""Inbound jobs: failed jobs come back through catch-up, payloads are not kept, old jobs are pruned."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from quote_desk.app import db, inbound
from quote_desk.app.inbound import InboundJobs
from quote_desk.app.pipeline import Pipeline
from quote_desk.connectors.base import ConnectorError, EventReference


class Reader:
    def __init__(self, error=None):
        self.error, self.calls = error, 0

    def fetch(self, ref):
        self.calls += 1
        raise self.error or ConnectorError("GET users/x returned 503")


@pytest.fixture
def setup(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'i.db'}")
    db.create_tables(engine)
    sessions = db.make_sessionmaker(engine)
    clock = {"now": db.utcnow()}
    reader = Reader()
    jobs = InboundJobs(sessions, Pipeline(sessions, None), {"microsoft_graph": reader}, now=lambda: clock["now"],
                       max_attempts=2)
    return jobs, sessions, clock, reader


REF = EventReference(source="microsoft_graph", external_id="m1", raw={})


def _fail(jobs, clock, n=2):
    for _ in range(n):
        clock["now"] += timedelta(hours=2)
        jobs.run_due()


def _job(sessions):
    with sessions() as s:
        return s.scalar(select(db.InboundJob))


def test_failed_job_is_requeued_by_catch_up_but_bounded(setup):
    jobs, sessions, clock, _ = setup
    assert jobs.enqueue(REF)
    _fail(jobs, clock)
    assert _job(sessions).state == "failed" and jobs.status()["failed_count"] == 1
    for round_ in range(inbound.MAX_REQUEUES):
        assert jobs.enqueue(REF), round_
        assert _job(sessions).state == "pending" and _job(sessions).attempts == 0
        _fail(jobs, clock)
    assert not jobs.enqueue(REF)  # poison message: stops after MAX_REQUEUES rounds
    assert _job(sessions).state == "failed"


def test_not_found_fails_early_and_is_not_requeued(setup):
    jobs, sessions, clock, reader = setup
    reader.error = ConnectorError("GET users/x/messages/m1 returned 404 ErrorItemNotFound")
    jobs.max_attempts = 8
    jobs.enqueue(REF)
    _fail(jobs, clock, n=inbound.NOT_FOUND_ATTEMPTS)
    job = _job(sessions)
    assert job.state == "failed" and job.attempts == inbound.NOT_FOUND_ATTEMPTS
    assert "not found" in job.last_error
    assert not jobs.enqueue(REF)


def test_unstorable_message_is_permanent(setup):
    jobs, sessions, clock, _ = setup
    jobs.enqueue(REF)
    job_id = _job(sessions).id
    jobs._finish(job_id, state="failed", error="not stored: too big", permanent=True)
    assert not jobs.enqueue(REF)


def test_done_job_payload_is_scrubbed_and_old_done_jobs_pruned(setup):
    jobs, sessions, clock, _ = setup
    ref = EventReference(source="web_form", external_id="f1",
                         raw={"id": "f1", "subject": "hi", "body": "secret " * 100,
                              "attachments": [{"name": "a.pdf", "content_base64": "AAAA" * 1000}]})
    jobs.enqueue(ref)
    job = _job(sessions)
    jobs._finish(job.id, state="done", request_id="R00001")
    assert _job(sessions).payload == {"id": "f1", "subject": "hi"}
    clock["now"] += timedelta(days=inbound.DONE_KEEP_DAYS + 1)
    assert jobs.prune_done() == 1 and _job(sessions) is None
