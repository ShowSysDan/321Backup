"""
Event reporting: one call writes to syslog (via the "321backup" logger) and
keeps a copy in the events table for the dashboard feed.

    event("INFO", "NIGHT_COPIED", "copied 2026-12-01 to Blue-1", drive="Blue-1", night="2026-12-01")

→ syslog line:  NIGHT_COPIED drive=Blue-1 night=2026-12-01 copied 2026-12-01 to Blue-1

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
    if not persist:
        return
    try:
        from app import db
        from app.models import Event
        from sqlalchemy.orm import Session

        # Separate session so a caller's pending transaction is never committed by us.
        with Session(db.engine) as s:
            s.add(Event(level=level, code=code[:48], message=line[:4000]))
            s.commit()
    except Exception:
        logging.getLogger(__name__).debug("event persist failed", exc_info=True)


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
