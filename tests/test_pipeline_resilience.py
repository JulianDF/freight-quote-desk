"""A damaged attachment or a crash never leaves a request without a visible result."""
import io
import zipfile
from datetime import timedelta

import openpyxl
import pytest
from sqlalchemy import select

from quote_desk.app import db
from quote_desk.app import pipeline as pl
from quote_desk.app.pipeline import DuplicateInProgress, IncomingAttachment, Pipeline

MSG = {"from_name": "Cust", "from_email": "c@example.com", "subject": "Quote please", "body": "see attached"}


@pytest.fixture
def sessions(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'p.db'}")
    db.create_tables(engine)
    return db.make_sessionmaker(engine)


def _bad_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    wb.active.append([1, 2])
    buf = io.BytesIO()
    wb.save(buf)
    zin, out = zipfile.ZipFile(io.BytesIO(buf.getvalue())), io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for i in zin.infolist():
            c = zin.read(i.filename)
            if i.filename.endswith("sheet1.xml"):
                c = c.replace(b"<v>1</v>", b"<v>1,5</v>")
            z.writestr(i.filename, c)
    return out.getvalue()


def test_damaged_workbook_gives_a_visible_result(sessions):
    p = Pipeline(sessions, extractor=None)
    res = p.process_request(MSG, [IncomingAttachment("packing.xlsx", _bad_xlsx())],
                            source="web_form", external_id="x1")
    assert res is not None and res.bucket
    assert p.find("web_form", "x1") is not None


def test_a_crash_inside_the_pipeline_stores_a_pipeline_error(sessions, monkeypatch):
    p = Pipeline(sessions, extractor=None)

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(pl, "materialise", boom)
    res = p.process_request(MSG, source="web_form", external_id="x2")
    assert res.status == "pipeline_error" and "disk full" in res.error
    assert res.bucket == "senior_review"
    # a later reprocess works once the fault is gone
    monkeypatch.undo()
    assert p.reprocess(res.request_id).status == "extraction_failed"


def test_stale_request_without_a_result_is_run_again(sessions):
    p = Pipeline(sessions, extractor=None)
    with sessions() as s:
        s.add(db.Request(id="R00001", source="web_form", external_id="x3", received_at="2026-01-01 10:00",
                         subject="s", body="b", message={}, created_at=db.utcnow() - timedelta(hours=1)))
        s.commit()
    assert not p.exists("web_form", "x3")  # stale: the next delivery processes it
    res = p.process_request(MSG, source="web_form", external_id="x3")
    assert res.request_id == "R00001" and p.find("web_form", "x3") is not None


def test_fresh_request_without_a_result_is_still_in_progress(sessions):
    p = Pipeline(sessions, extractor=None)
    with sessions() as s:
        s.add(db.Request(id="R00001", source="web_form", external_id="x4", received_at="2026-01-01 10:00",
                         subject="s", body="b", message={}))
        s.commit()
    assert p.exists("web_form", "x4")
    with pytest.raises(DuplicateInProgress):
        p.process_request(MSG, source="web_form", external_id="x4")


def test_recover_stale_runs_requests_left_without_a_result(sessions):
    p = Pipeline(sessions, extractor=None)
    with sessions() as s:
        s.add(db.Request(id="R00001", source="manual", received_at="2026-01-01 10:00", subject="s", body="b",
                         message={}, created_at=db.utcnow() - timedelta(hours=1)))
        s.commit()
    assert p.recover_stale() == ["R00001"]
    with sessions() as s:
        assert s.scalar(select(db.PipelineResult)) is not None


def test_filenames_are_limited_by_bytes_and_keep_the_extension():
    name = "ü" * 200 + ".xlsx"  # 200 characters, 405 bytes
    safe = pl.safe_filename(name, 0)
    assert len(safe.encode()) <= pl.MAX_FILENAME_BYTES and safe.endswith(".xlsx")


def test_materialise_copes_with_a_too_long_stored_name(tmp_path):
    att = db.StoredAttachment(position=0, filename="é" * 200 + ".pdf", size=1, data=b"x")
    with pl.materialise([att]) as paths:
        assert paths[0].read_bytes() == b"x" and paths[0].suffix == ".pdf"
