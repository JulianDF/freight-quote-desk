"""Inbound jobs: persist first, then fetch and process, with retries. Nothing acknowledged is lost.

- A webhook (Microsoft Graph notification, web form submission) stores one `inbound_jobs` row per
  message before it answers. Graph does not redeliver a notification that was answered with 2xx, so the
  row is what keeps the message: if the fetch fails, the process restarts or the pipeline raises, the
  job stays in the table and is tried again.
- `InboundJobs.run_due()` claims due jobs atomically (a conditional UPDATE, so two workers never run
  the same job), fetches the message through the source's reader, stores and processes it with
  `Pipeline.process_request`, and marks the job done. A failure is retried with exponential backoff
  (30 s, 1 min, 2 min ... at most 1 hour) up to MAX_ATTEMPTS, then the job is marked failed and shown
  in /api/status. A message that cannot be stored (IntakeError) fails at once.
- `run_forever()` runs in the app's lifespan: at start-up it resumes unfinished jobs (pending, or
  running with an expired lease after a crash), then checks every few seconds.
- `catch_up()` lists recent inbox messages through Microsoft Graph (GraphMailbox.list_since) and
  enqueues the ones not stored yet, de-duplicated on the Graph message id. It runs at start-up and
  after each subscription renewal, so mail that arrived while the app was down, or whose notification
  was missed, is still read.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from quote_desk.connectors.base import EventReference

from .db import InboundJob, Request, utcnow
from .pipeline import DuplicateInProgress, IntakeError

log = logging.getLogger("quote_desk.inbound")

MAX_ATTEMPTS = 8
BASE_DELAY_SECONDS = 30
MAX_DELAY_SECONDS = 3600
LEASE_SECONDS = 600
CHECK_EVERY_SECONDS = 15
CATCH_UP_DEFAULT_HOURS = 24  # with no Graph message stored yet
CATCH_UP_MAX_DAYS = 7
CATCH_UP_OVERLAP = timedelta(hours=1)


def backoff(attempts: int) -> float:
    return float(min(BASE_DELAY_SECONDS * 2 ** max(0, attempts - 1), MAX_DELAY_SECONDS))


class InboundJobs:
    def __init__(self, sessions, pipeline, readers: Mapping[str, object], *, mailbox: str = "",
                 on_stored: Mapping[str, Callable[[str], None]] | None = None, now: Callable[[], datetime] = utcnow,
                 max_attempts: int = MAX_ATTEMPTS):
        self.sessions, self.pipeline, self.readers = sessions, pipeline, dict(readers)
        self.mailbox = mailbox
        self.on_stored = dict(on_stored or {})
        self._now = now
        self.max_attempts = max_attempts

    # --- enqueue ---------------------------------------------------------------------------------
    def enqueue(self, ref: EventReference) -> bool:
        """Store a job for `ref`. False when the message is already stored or already queued."""
        if self.pipeline.exists(ref.source, ref.external_id):
            return False
        with self.sessions() as s:
            if s.scalar(select(func.count()).select_from(InboundJob).where(
                    InboundJob.source == ref.source, InboundJob.external_id == ref.external_id)):
                return False
            s.add(InboundJob(source=ref.source, external_id=ref.external_id, resource=ref.resource or "",
                             payload=ref.raw or {}, state="pending", next_attempt_at=self._now()))
            try:
                s.commit()
            except IntegrityError:  # another worker queued it at the same moment
                s.rollback()
                return False
        return True

    def enqueue_all(self, refs: list[EventReference]) -> int:
        return sum(1 for ref in refs if self.enqueue(ref))

    # --- processing -------------------------------------------------------------------------------
    def _claim(self, job_id: int) -> bool:
        now = self._now()
        with self.sessions() as s:
            res = s.execute(update(InboundJob).where(
                InboundJob.id == job_id,
                or_((InboundJob.state == "pending") & (InboundJob.next_attempt_at <= now),
                    (InboundJob.state == "running") & (InboundJob.lease_until < now)))
                .values(state="running", lease_until=now + timedelta(seconds=LEASE_SECONDS), updated_at=now))
            s.commit()
            return res.rowcount == 1

    def due_ids(self, limit: int = 50) -> list[int]:
        now = self._now()
        with self.sessions() as s:
            return list(s.scalars(select(InboundJob.id).where(or_(
                (InboundJob.state == "pending") & (InboundJob.next_attempt_at <= now),
                (InboundJob.state == "running") & (InboundJob.lease_until < now)))
                .order_by(InboundJob.id).limit(limit)))

    def run_due(self) -> int:
        """Process every due job once. Returns the number processed successfully."""
        done = 0
        for job_id in self.due_ids():
            if self._claim(job_id) and self.process(job_id):
                done += 1
        return done

    def _finish(self, job_id: int, *, state: str, error: str | None = None, request_id: str | None = None,
                retry: bool = False) -> None:
        now = self._now()
        with self.sessions() as s:
            job = s.get(InboundJob, job_id)
            if job is None:
                return
            job.updated_at, job.lease_until = now, None
            if retry:
                job.attempts += 1
                job.last_error = (error or "")[:2000]
                if job.attempts >= self.max_attempts:
                    job.state = "failed"
                    log.error("inbound %s message %s: giving up after %s attempts: %s", job.source,
                              job.external_id, job.attempts, error)
                else:
                    job.state = "pending"
                    job.next_attempt_at = now + timedelta(seconds=backoff(job.attempts))
                    log.warning("inbound %s message %s: attempt %s failed, retry in %s s: %s", job.source,
                                job.external_id, job.attempts, int(backoff(job.attempts)), error)
            else:
                job.state, job.request_id = state, request_id
                if error:
                    job.last_error = error[:2000]
            s.commit()

    def process(self, job_id: int) -> bool:
        from .integrations import pipeline_message  # late import: integrations imports this module

        with self.sessions() as s:
            job = s.get(InboundJob, job_id)
            if job is None:
                return False
            ref = EventReference(source=job.source, external_id=job.external_id, resource=job.resource,
                                 raw=dict(job.payload or {}))
        existing = self.pipeline.find(ref.source, ref.external_id)
        if existing is not None:
            self._finish(job_id, state="done", request_id=existing.request_id)
            self._stored(ref)
            return True
        reader = self.readers.get(ref.source)
        if reader is None:
            self._finish(job_id, state="pending", error=f"no reader for {ref.source}", retry=True)
            return False
        try:
            msg = reader.fetch(ref)
            message, atts = pipeline_message(msg, self.mailbox)
            message["received_at"] = msg.received_at.astimezone(timezone.utc).isoformat() if msg.received_at else None
            res = self.pipeline.process_request(message, atts, source=msg.source, external_id=msg.external_id,
                                                actor=msg.source)
        except DuplicateInProgress as e:
            self._finish(job_id, state="pending", error=str(e), retry=True)
            return False
        except IntakeError as e:  # the message cannot be stored as it is: retrying will not help
            log.warning("inbound %s message %s not stored: %s", ref.source, ref.external_id, e)
            self._finish(job_id, state="failed", error=f"not stored: {e}")
            return False
        except Exception as e:  # network, token, Graph 5xx, database: kept and retried
            self._finish(job_id, state="pending", error=f"{type(e).__name__}: {str(e)[:300]}", retry=True)
            return False
        self._finish(job_id, state="done", request_id=res.request_id)
        self._stored(ref)
        return True

    def _stored(self, ref: EventReference) -> None:
        hook = self.on_stored.get(ref.source)
        if hook:
            hook(ref.external_id)

    # --- Microsoft Graph catch-up -----------------------------------------------------------------
    def catch_up_since(self, source: str = "microsoft_graph") -> datetime:
        """From one hour before the newest stored message of `source` (at most CATCH_UP_MAX_DAYS back);
        CATCH_UP_DEFAULT_HOURS back when none is stored yet."""
        now = datetime.now(timezone.utc)
        with self.sessions() as s:
            latest = s.scalar(select(func.max(Request.received_at)).where(Request.source == source))
        if latest:
            since = datetime.fromisoformat(latest).replace(tzinfo=timezone.utc) - CATCH_UP_OVERLAP
        else:
            since = now - timedelta(hours=CATCH_UP_DEFAULT_HOURS)
        return max(since, now - timedelta(days=CATCH_UP_MAX_DAYS))

    def catch_up(self, mailbox_reader, since: datetime | None = None) -> int:
        """List recent inbox messages and queue the ones not stored yet. Returns the number queued.
        Failures are logged; the next renewal or restart tries again."""
        if mailbox_reader is None or not hasattr(mailbox_reader, "list_since"):
            return 0
        since = since or self.catch_up_since(getattr(mailbox_reader, "source", "microsoft_graph"))
        try:
            refs = mailbox_reader.list_since(since)
        except Exception as e:
            log.warning("Microsoft Graph catch-up failed (retried at the next renewal or restart): %s: %s",
                        type(e).__name__, str(e)[:300])
            return 0
        queued = self.enqueue_all(refs)
        if queued:
            log.info("Microsoft Graph catch-up: %s message(s) since %s queued", queued, since.isoformat())
        return queued

    # --- status and background loop -------------------------------------------------------------
    def status(self) -> dict:
        with self.sessions() as s:
            counts = dict(s.execute(select(InboundJob.state, func.count()).group_by(InboundJob.state)).all())
            failed = [{"source": j.source, "external_id": j.external_id, "attempts": j.attempts,
                       "error": j.last_error} for j in s.scalars(
                select(InboundJob).where(InboundJob.state == "failed").order_by(InboundJob.id.desc()).limit(10))]
        return {"counts": counts, "failed": failed}

    async def run_forever(self, *, check_every: float = CHECK_EVERY_SECONDS,
                          start_up: Callable[[], object] | None = None) -> None:
        if start_up is not None:
            await asyncio.to_thread(start_up)
        while True:
            try:
                await asyncio.to_thread(self.run_due)
            except Exception as e:  # database briefly unavailable: keep the loop alive
                log.warning("inbound jobs: %s: %s", type(e).__name__, str(e)[:300])
            await asyncio.sleep(check_every)
