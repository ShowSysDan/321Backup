"""
Event reporting: one call writes to syslog (via the "321backup" logger) and
keeps a copy in the events table for the dashboard feed.

    event("INFO", "NIGHT_COPIED", "copied 2026-12-01 to Blue-1", drive="Blue-1", night="2026-12-01")

→ syslog line:  NIGHT_COPIED drive=Blue-1 night=2026-12-01 copied 2026-12-01 to Blue-1

A few one-off ERROR codes (ntfy.EVENT_CODES) are also queued for the ntfy topic.

Never raises — reporting must not break the operation being reported.
"""
import logging
from datetime import datetime, timedelta

_log = logging.getLogger("321backup.events")
_LEVELS = {"INFO": logging.INFO, "WARNING": logging.WARNING, "ERROR": logging.ERROR}
MAX_EVENTS = 5000
JOB_LOG_KEEP_DAYS = 180     # log lines of finished jobs; the Job rows themselves are kept


def _fmt_value(v) -> str:
    s = str(v)
    if not s or any(c.isspace() for c in s) or '"' in s:
        return '"' + s.replace('"', '\\"') + '"'
    return s


def format_event(code: str, message: str, **fields) -> str:
    parts = [code]
    parts += [f"{k}={_fmt_value(v)}" for k, v in fields.items() if v is not None]
    if message:
        parts.append(message)
    return " ".join(parts)


def event(level: str, code: str, message: str = "", persist: bool = True, **fields) -> None:
    level = (level or "INFO").upper()
    line = format_event(code, message, **fields)
    try:
        _log.log(_LEVELS.get(level, logging.INFO), line)
    except Exception:
        pass
    if level == "ERROR":
        try:
            from app.services import ntfy
            ntfy.notify_event(level, code, line)     # only its few one-off codes; never blocks
        except Exception:
            pass
    if not persist:
        return
    try:
        row = dict(ts=datetime.utcnow(), level=level, code=code[:48], message=line[:4000])
        caller = _caller_session_holding_write_lock()
        if caller is not None:
            # Our separate connection would wait for the caller's own write lock (the
            # full busy_timeout, under whatever lock the caller holds) and then fail.
            # Write it as soon as the caller's transaction ends instead.
            caller.info.setdefault(_DEFERRED, []).append(row)
            return
        _persist([row])
    except Exception:
        logging.getLogger(__name__).warning("event persist failed: %s", code, exc_info=True)


_DEFERRED = "321backup_deferred_events"


def _persist(rows: list[dict]) -> None:
    from app import db
    from app.models import Event
    from sqlalchemy.orm import Session

    # Separate session so a caller's pending transaction is never committed by us.
    with Session(db.engine) as s:
        s.add_all(Event(**r) for r in rows)
        s.commit()


def _caller_session_holding_write_lock():
    """The calling app context's session when it has flushed (uncommitted) writes, i.e.
    holds SQLite's single write lock; else None."""
    from flask import has_app_context
    if not has_app_context():
        return None
    from app import db
    sess = db.session()
    if not sess.in_transaction():
        return None
    try:
        raw = sess.connection().connection.dbapi_connection
    except Exception:
        return None          # e.g. the caller's transaction already failed: write separately
    return sess if getattr(raw, "in_transaction", False) else None


def _write_deferred(session, transaction) -> None:
    if transaction.parent is not None:
        return
    rows = session.info.pop(_DEFERRED, None)
    if not rows:
        return
    # Written whether the caller committed or rolled back: what was reported happened.
    try:
        _persist(rows)
    except Exception:
        logging.getLogger(__name__).warning("deferred event persist failed (%d events)", len(rows),
                                            exc_info=True)


def _install_listener() -> None:
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import Session
    if not sa_event.contains(Session, "after_transaction_end", _write_deferred):
        sa_event.listen(Session, "after_transaction_end", _write_deferred)


_install_listener()


def trim_events(keep: int = MAX_EVENTS, older_than_days: int = 180) -> int:
    from app import db
    from app.models import Event

    cutoff_id = db.session.query(Event.id).order_by(Event.id.desc()).offset(keep).limit(1).scalar()
    n = 0
    if cutoff_id:
        n += Event.query.filter(Event.id <= cutoff_id).delete(synchronize_session=False)
    n += Event.query.filter(Event.ts < datetime.utcnow() - timedelta(days=older_than_days)).delete(
        synchronize_session=False)
    db.session.commit()
    return n


def trim_job_logs(older_than_days: int = JOB_LOG_KEEP_DAYS) -> int:
    """Delete the log lines of jobs that finished more than ``older_than_days`` ago.
    Without this, job_logs grows by every line every job ever wrote. The Job rows
    (kind, status, summary, times) are kept, so the job list stays complete."""
    from sqlalchemy import select
    from app import db
    from app.models import Job, JobLog

    cutoff = datetime.utcnow() - timedelta(days=older_than_days)
    old = select(Job.id).where(Job.finished_at.isnot(None), Job.finished_at < cutoff)
    n = JobLog.query.filter(JobLog.job_id.in_(old)).delete(synchronize_session=False)
    db.session.commit()
    return n
