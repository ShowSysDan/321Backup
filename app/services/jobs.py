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

Robustness:
  * ``run_job_now`` guards the whole life cycle: a failure to record the end of a
    job (database error) is retried, and if it still fails the runner reports
    itself broken (``runner_error()``; health() goes DOWN) instead of leaving a
    job "running" for ever.
  * ``submit(dedupe=...)`` never merges into a stale row (a "running" job this
    process is not running): such a row is closed as failed first.
  * ``worker_alive()`` / ``ensure_worker()`` let the watchdog (scheduler.py)
    notice a dead worker thread and start a new one.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import traceback
from datetime import datetime
from types import SimpleNamespace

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
_runner_error: str | None = None       # set when the runner could not record a job's end
FINISH_ATTEMPTS = 3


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

    def status(self, text: str) -> None:
        """A live one-line status while the job runs (shown as its summary on the job page,
        the jobs list and the dashboard); the end of the job replaces it."""
        from app import db
        job = self.job
        if job is not None and job.summary != text[:512]:
            job.summary = text[:512]
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
                logger.exception("job %s: could not record its status", self.job_id)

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


def _close_stale(job) -> bool:
    """A 'running' row this process is not running can never finish (its end could not
    be recorded, or it belongs to a dead worker): mark it failed. Returns True when the
    row is no longer live (closed here, or it reached an end meanwhile), so it must not
    absorb a new submit."""
    from app import db
    from app.models import Job
    if job.status != "running" or job.id == _current_job_id:
        return False
    # Conditional: the row read above may be stale, and a plain ORM write would
    # overwrite an end the worker committed in the meantime.
    n = (Job.query.filter(Job.id == job.id, Job.status == "running", Job.finished_at.is_(None))
         .update({"status": "failed", "finished_at": datetime.utcnow(),
                  "summary": "lost by the job runner (it never recorded an end); closed"},
                 synchronize_session=False))
    db.session.commit()
    if not n:
        return True
    logger.error("job %s was 'running' but not being run; marked failed", job.id)
    try:
        from app.services.events import event
        event("ERROR", "JOB_LOST", f"{job.kind} job #{job.id} was stuck as running and was closed", job=job.id)
    except Exception:
        pass
    return True


def submit(kind: str, handler: str, *, drive_id=None, night=None, params: dict | None = None,
           trigger: str = "manual", dedupe: bool | str = True):
    """Queue a job. With dedupe=True an identical queued/running (kind, drive_id) job is
    returned instead; with dedupe="queued" only a queued one is (a running job may be
    past the point where it could do the new work, e.g. a sync whose drive was pulled
    and reinserted). The returned existing job has ``deduped = True``."""
    from app import db
    from app.models import Job

    if handler not in _handlers:
        raise ValueError(f"no job handler registered as {handler!r}")
    with _lock:
        if dedupe:
            statuses = ("queued",) if dedupe == "queued" else ("queued", "running")
            for existing in (Job.query.filter(Job.kind == kind, Job.drive_id == drive_id,
                                              Job.status.in_(statuses))
                             .order_by(Job.id.desc()).all()):
                if _close_stale(existing):
                    continue
                existing.deduped = True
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
    # Conditional updates: the worker may be moving the row from queued to running right
    # now, and an unguarded write would mark a running job 'cancelled' without stopping it.
    n = (Job.query.filter(Job.id == job_id, Job.status == "queued")
         .update({"status": "cancelled", "finished_at": datetime.utcnow(),
                  "summary": "cancelled before start"}, synchronize_session=False))
    if not n:
        n = (Job.query.filter(Job.id == job_id, Job.status == "running")
             .update({"cancel_requested": True}, synchronize_session=False))
        if n:
            _cancel_flags.add(job_id)
    db.session.commit()
    return bool(n)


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

def runner_error() -> str | None:
    """Why the job runner is not trustworthy right now (health() reports it), or None."""
    if _runner_error:
        return _runner_error
    if _worker is not None and not _worker.is_alive():
        return "the job worker thread has stopped"
    return None


def worker_alive() -> bool:
    return _worker is None or _worker.is_alive()


def ensure_worker(app) -> bool:
    """Start a new worker thread if the old one died. Returns True if one was started."""
    global _worker
    if _worker is None or _worker.is_alive():
        return False
    _worker = threading.Thread(target=_worker_loop, args=(app,), name="321backup-jobs", daemon=True)
    _worker.start()
    return True


def _record_end(job_id: int, status: str, summary: str):
    from app import db
    from app.models import Job

    db.session.rollback()
    job = db.session.get(Job, job_id)
    if job is None:
        return None
    job.status = status
    job.summary = (summary or "")[:512]
    job.finished_at = datetime.utcnow()
    if status in ("ok", "warning"):
        job.progress = 100
    db.session.commit()
    return job


def _finish(job_id: int, status: str, summary: str) -> None:
    global _runner_error
    import time
    from app import db
    from app.services.events import event

    job = None
    for attempt in range(FINISH_ATTEMPTS):
        try:
            job = _record_end(job_id, status, summary)
            break
        except Exception as exc:
            try:
                db.session.rollback()
            except Exception:
                pass
            logger.error("job %s: could not record its end (attempt %d): %s", job_id, attempt + 1, exc)
            if attempt + 1 == FINISH_ATTEMPTS:
                _runner_error = (f"could not record the end of job #{job_id} ({type(exc).__name__}: {exc}); "
                                 "check the app database and disk space, then restart 321backup")
                event("ERROR", "JOB_RUNNER_ERROR", _runner_error, persist=False, job=job_id)
                return
            time.sleep(0.2 * (attempt + 1))
    if job is None:
        return
    _runner_error = None

    level = {"ok": "INFO", "skipped": "INFO", "warning": "WARNING",
             "cancelled": "WARNING"}.get(status, "ERROR")
    event(level, f"JOB_{status.upper()}", f"{job.kind}: {job.summary}", job=job.id,
          drive=(job.drive.name if job.drive else None))

    if job.kind == "sync" and job.drive_id is not None:
        try:
            from app.services import health
            # Read SMART once the copy is over (never during it); it runs on the scheduler.
            health.request(_app, job.drive_id, "after_sync")
        except Exception:
            logger.exception("SMART reading after job %s could not be queued", job_id)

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
    _current_job_id = job_id          # before the row says "running" (see _close_stale)
    try:
        # Only a row that is still queued starts: cancel() may have won the race.
        started = (Job.query.filter(Job.id == job_id, Job.status == "queued")
                   .update({"status": "running", "started_at": datetime.utcnow()},
                           synchronize_session=False))
        db.session.commit()
        params = job.params_dict if started else {}
    except Exception as exc:
        db.session.rollback()
        logger.exception("job %s could not be started", job_id)
        try:
            _finish(job_id, "failed", f"could not start: {type(exc).__name__}: {exc}")
        finally:
            _current_job_id = None
        return "failed"
    if not started:
        _current_job_id = None
        try:
            job = db.session.get(Job, job_id)
            return job.status if job else "missing"
        except Exception:
            db.session.rollback()
            return "cancelled"
    try:
        from app.services import identify
        identify.stop_for_job(job)       # a blinking bay never competes with a job
    except Exception:
        logger.exception("job %s: could not stop identify", job_id)
    ctx = JobContext(app, job_id)
    summary, status = "interrupted", "failed"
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
        try:
            ctx.error(summary)
        except Exception:
            pass
        logger.error("job %s failed:\n%s", job_id, traceback.format_exc())
    finally:
        _cancel_flags.discard(job_id)
        try:
            # Always record the end, whatever happened above (including BaseException).
            _finish(job_id, status, summary)
        finally:
            # Only once the end is committed: until then the row says 'running', and a
            # submit() that saw it without a current id would close it as lost.
            _current_job_id = None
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


def recover_interrupted(app) -> list:
    """Jobs left queued/running by a previous process can never finish: fail them, with
    an ERROR event for each job that was running (WARNING for queued ones). Returns the
    jobs closed. The drives they used keep their dirty flag / repair list, so they are
    checked before their next use (drive_manager)."""
    from app import db
    from app.models import Job
    from app.services.events import event

    stale = Job.query.filter(Job.status.in_(("queued", "running"))).all()
    for j in stale:
        was = j.status
        j.status = "failed"
        j.finished_at = datetime.utcnow()
        j.summary = ("interrupted: 321Backup stopped while this job was running" if was == "running"
                     else "not started: 321Backup stopped while this job was queued")
    if stale:
        db.session.commit()
        logger.warning("jobs: marked %d interrupted job(s) failed", len(stale))
        for j in stale:
            running = j.summary.startswith("interrupted")
            event("ERROR" if running else "WARNING", "JOB_INTERRUPTED",
                  f"{j.kind} job #{j.id}" + (f" on {j.drive.name}" if j.drive else "") + f": {j.summary}",
                  job=j.id)
    return stale


def init_runner(app) -> None:
    global _worker, _app
    _app = app
    if _worker is not None:
        return
    with app.app_context():
        # Plain copies: the rows would be detached from this session on the job thread.
        stale = [SimpleNamespace(id=j.id, kind=j.kind, params_dict=j.params_dict)
                 for j in recover_interrupted(app)]     # database only, fast
    # The rest of the recovery (unmounting drives a crash left mounted) can block for
    # minutes on a hung USB device. create_app runs inside gunicorn's worker boot, whose
    # --timeout would kill and re-fork the worker in a loop, so it runs on the job
    # thread instead: no job can start before it is done, as jobs only run there.
    from app.services import drive_manager
    drive_manager._startup_recovering = True
    _worker = threading.Thread(target=_startup_then_loop, args=(app, stale),
                               name="321backup-jobs", daemon=True)
    _worker.start()


def _startup_then_loop(app, stale) -> None:
    with app.app_context():
        try:
            from app.services import watchdog
            watchdog.startup_recovery(app, stale)
        except Exception:
            logger.exception("start-up recovery failed")
        finally:
            from app.services import drive_manager
            drive_manager._startup_recovering = False
            try:
                from app import db
                db.session.remove()
            except Exception:
                pass
    _worker_loop(app)


def set_app(app) -> None:
    """Tests: let _finish() reach the app without starting the worker thread."""
    global _app
    _app = app
