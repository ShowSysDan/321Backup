"""
Job runner: every disk- or database-heavy operation is a Job row executed by
ONE background worker thread, strictly one at a time (two copies onto the dock
at once would only make both slower, and a restore must never overlap a sync).

Handlers are plain functions registered by name:

    def run_sync(ctx: JobContext, drive_id: int) -> str | None: ...
    register_handler("sync.run_sync", run_sync)
    submit("sync", "sync.run_sync", drive_id=3, params={"drive_id": 3}, trigger="insert")

The worker calls handler(ctx, **job.params). Outcome:
  * returns normally        → "ok" (or "warning" if ctx.warn()/ctx.log(..., "WARNING") was used)
  * raises JobSkipped(msg)  → "skipped"   (e.g. nothing new to copy)
  * raises JobCancelled     → "cancelled"
  * raises anything else    → "failed"

Each finished sync/scrub/verify/restore job pushes its result to Uptime Kuma.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import traceback
from datetime import datetime

logger = logging.getLogger(__name__)

KUMA_KINDS = {"sync", "scrub", "verify_restore", "restore"}
_TERMINAL = {"ok", "warning", "failed", "cancelled", "skipped"}

_handlers: dict = {}
_queue: "queue.Queue[int]" = queue.Queue()
_worker: threading.Thread | None = None
_current_job_id: int | None = None
_cancel_flags: set[int] = set()
_app = None
_lock = threading.Lock()


class JobCancelled(Exception):
    pass


class JobSkipped(Exception):
    pass


class JobContext:
    """Passed to handlers. All methods are safe to call from the worker thread."""

    def __init__(self, app, job_id: int):
        self.app = app
        self.job_id = job_id
        self.warned = False
        self._last_progress = -1

    @property
    def job(self):
        from app import db
        from app.models import Job
        return db.session.get(Job, self.job_id)

    def log(self, message: str, level: str = "INFO") -> None:
        from app import db
        from app.models import JobLog
        from app.services.events import event

        level = level.upper()
        if level in ("WARNING", "ERROR"):
            self.warned = True
        try:
            db.session.add(JobLog(job_id=self.job_id, level=level, message=str(message)[:8000]))
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("job %s: failed to persist log line", self.job_id)
        job = self.job
        kind = job.kind if job else "job"
        event(level, f"JOB_{kind.upper()}", str(message), persist=False, job=self.job_id)

    def info(self, msg):
        self.log(msg, "INFO")

    def warn(self, msg):
        self.log(msg, "WARNING")

    def error(self, msg):
        self.log(msg, "ERROR")

    def progress(self, pct: float) -> None:
        from app import db
        pct = max(0, min(100, int(pct)))
        if pct == self._last_progress:
            return
        self._last_progress = pct
        job = self.job
        if job:
            job.progress = pct
            db.session.commit()

    def cancel_requested(self) -> bool:
        """True once cancel() was called for this job.

        Live cancels are seen through the in-process flag set by cancel(). The DB flag is
        read with a column query (never expire_all(), which would throw away attribute
        changes the handler has not flushed yet), and only when the handler's session holds
        no pending changes, so the check never flushes half-finished work."""
        from app import db
        from app.models import Job
        if self.job_id in _cancel_flags:
            return True
        s = db.session
        if s.new or s.dirty or s.deleted:
            return False
        val = s.query(Job.cancel_requested).filter(Job.id == self.job_id).scalar()
        return bool(val)

    def check_cancel(self) -> None:
        if self.cancel_requested():
            raise JobCancelled("cancelled by user")


# ── Registration / submission ────────────────────────────────────────────

def register_handler(name: str, fn) -> None:
    _handlers[name] = fn


def submit(kind: str, handler: str, *, drive_id=None, night=None, params: dict | None = None,
           trigger: str = "manual", dedupe: bool = True):
    """Queue a job. With dedupe, an identical queued/running (kind, drive_id) job is returned instead."""
    from app import db
    from app.models import Job

    if handler not in _handlers:
        raise ValueError(f"no job handler registered as {handler!r}")
    with _lock:
        if dedupe:
            existing = (Job.query.filter(Job.kind == kind, Job.drive_id == drive_id,
                                         Job.status.in_(("queued", "running")))
                        .order_by(Job.id.desc()).first())
            if existing:
                return existing
        job = Job(kind=kind, handler=handler, drive_id=drive_id, night=night,
                  params=json.dumps(params or {}, default=str), trigger=trigger, status="queued")
        db.session.add(job)
        db.session.commit()
        _queue.put(job.id)
    from app.services.events import event
    event("INFO", "JOB_QUEUED", f"{kind} queued ({trigger})", job=job.id,
          drive=(job.drive.name if job.drive else None))
    return job


def cancel(job_id: int) -> bool:
    from app import db
    from app.models import Job

    job = db.session.get(Job, job_id)
    if not job or job.status in _TERMINAL:
        return False
    if job.status == "queued":
        job.status = "cancelled"
        job.finished_at = datetime.utcnow()
        job.summary = "cancelled before start"
    else:
        job.cancel_requested = True
        _cancel_flags.add(job_id)
    db.session.commit()
    return True


def current_job_id() -> int | None:
    return _current_job_id


def is_busy() -> bool:
    return _current_job_id is not None or not _queue.empty()


def busy_drive_ids() -> set[int]:
    """Drives referenced by queued or running jobs."""
    from app.models import Job
    return {j.drive_id for j in Job.query.filter(Job.status.in_(("queued", "running")),
                                                 Job.drive_id.isnot(None)).all()}


# ── Worker ───────────────────────────────────────────────────────────────

def _finish(job_id: int, status: str, summary: str) -> None:
    from app import db
    from app.models import Job
    from app.services.events import event

    db.session.rollback()
    job = db.session.get(Job, job_id)
    if job is None:
        return
    job.status = status
    job.summary = (summary or "")[:512]
    job.finished_at = datetime.utcnow()
    if status in ("ok", "warning"):
        job.progress = 100
    db.session.commit()

    level = {"ok": "INFO", "skipped": "INFO", "warning": "WARNING",
             "cancelled": "WARNING"}.get(status, "ERROR")
    event(level, f"JOB_{status.upper()}", f"{job.kind}: {job.summary}", job=job.id,
          drive=(job.drive.name if job.drive else None))

    if job.kind in KUMA_KINDS and status != "cancelled":
        try:
            from app.services import kuma
            # Kuma always gets overall health (kuma.health); the job result is in the message.
            kuma.push_after_job(_app, job)
        except Exception:
            logger.exception("kuma push after job %s failed", job_id)


def run_job_now(app, job_id: int) -> str:
    """Execute one job synchronously in the calling thread (worker + tests). Returns final status."""
    global _current_job_id
    from app import db
    from app.models import Job

    job = db.session.get(Job, job_id)
    if job is None or job.status != "queued":
        return job.status if job else "missing"
    fn = _handlers.get(job.handler)
    job.status = "running"
    job.started_at = datetime.utcnow()
    db.session.commit()
    params = job.params_dict
    ctx = JobContext(app, job_id)
    _current_job_id = job_id
    try:
        if fn is None:
            raise RuntimeError(f"unknown handler {job.handler}")
        ctx.info(f"started {job.kind} ({job.trigger})")
        summary = fn(ctx, **params) or "done"
        status = "warning" if ctx.warned else "ok"
    except JobSkipped as exc:
        summary, status = str(exc) or "nothing to do", "skipped"
        ctx.info(f"skipped: {summary}")
    except JobCancelled as exc:
        summary, status = str(exc) or "cancelled", "cancelled"
        ctx.warn(summary)
    except Exception as exc:
        db.session.rollback()
        summary, status = f"{type(exc).__name__}: {exc}", "failed"
        ctx.error(summary)
        logger.error("job %s failed:\n%s", job_id, traceback.format_exc())
    finally:
        _current_job_id = None
        _cancel_flags.discard(job_id)
    _finish(job_id, status, summary)
    return status


def _worker_loop(app):
    while True:
        job_id = _queue.get()
        try:
            with app.app_context():
                run_job_now(app, job_id)
        except Exception:
            logger.exception("job worker: unexpected error on job %s", job_id)
        finally:
            try:
                from app import db
                with app.app_context():
                    db.session.remove()
            except Exception:
                pass
            _queue.task_done()


def recover_interrupted(app) -> None:
    """Jobs left queued/running by a previous process can never finish: fail them."""
    from app import db
    from app.models import Job

    stale = Job.query.filter(Job.status.in_(("queued", "running"))).all()
    for j in stale:
        j.status = "failed"
        j.finished_at = datetime.utcnow()
        j.summary = "interrupted by an app restart"
    if stale:
        db.session.commit()
        logger.warning("jobs: marked %d interrupted job(s) failed", len(stale))


def init_runner(app) -> None:
    global _worker, _app
    _app = app
    if _worker is not None:
        return
    with app.app_context():
        recover_interrupted(app)
    _worker = threading.Thread(target=_worker_loop, args=(app,), name="321backup-jobs", daemon=True)
    _worker.start()


def set_app(app) -> None:
    """Tests: let _finish() reach the app without starting the worker thread."""
    global _app
    _app = app
