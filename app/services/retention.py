"""
History retention: the tables nothing else prunes (events, job logs and SMART readings
have their own trims in events.py / health.py).

prune() runs daily from the scheduler's events_trim job (04:10, a quiet time). It deletes

  * finished jobs (and their log lines) older than JOB_KEEP_DAYS, except
      - restore and verify-restore jobs: few, and they are a drive's recovery track
        record (usage.drive_record);
      - the newest job of each (drive, kind, status): "last sync / scrub / failure"
        lookups (Kuma, health, the status readout) keep an answer however old;
  * closed dock visits older than VISIT_KEEP_DAYS, keeping the newest VISIT_KEEP_MIN of
    each drive (the visit history page shows that many).

Never touches queued or running jobs, or an open visit (removed_at None).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

JOB_KEEP_DAYS = 365
VISIT_KEEP_DAYS = 730
VISIT_KEEP_MIN = 50
KEEP_JOB_KINDS = ("restore", "verify_restore")
_FINISHED = ("ok", "warning", "failed", "cancelled", "skipped")


def prune_jobs(now: datetime | None = None, keep_days: int = JOB_KEEP_DAYS) -> int:
    from sqlalchemy import func, select
    from app import db
    from app.models import Job, JobLog

    cutoff = (now or datetime.utcnow()) - timedelta(days=keep_days)
    newest = (select(func.max(Job.id)).group_by(Job.drive_id, Job.kind, Job.status)
              .scalar_subquery())
    old = (select(Job.id).where(Job.status.in_(_FINISHED), Job.finished_at.isnot(None),
                                Job.finished_at < cutoff, Job.kind.notin_(KEEP_JOB_KINDS),
                                Job.id.notin_(newest)))
    ids = [r[0] for r in db.session.execute(old)]
    n = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        # Explicitly, not by relying on ON DELETE CASCADE (needs PRAGMA foreign_keys).
        JobLog.query.filter(JobLog.job_id.in_(chunk)).delete(synchronize_session=False)
        n += Job.query.filter(Job.id.in_(chunk)).delete(synchronize_session=False)
        db.session.commit()
    return n


def prune_visits(now: datetime | None = None, keep_days: int = VISIT_KEEP_DAYS,
                 keep_min: int = VISIT_KEEP_MIN) -> int:
    from app import db
    from app.models import DriveVisit

    cutoff = (now or datetime.utcnow()) - timedelta(days=keep_days)
    n = 0
    for (drive_id,) in db.session.query(DriveVisit.drive_id).distinct().all():
        floor = (db.session.query(DriveVisit.id).filter(DriveVisit.drive_id == drive_id)
                 .order_by(DriveVisit.id.desc()).offset(keep_min - 1).limit(1).scalar())
        if floor is None:
            continue                          # fewer than keep_min visits
        n += (DriveVisit.query.filter(DriveVisit.drive_id == drive_id, DriveVisit.id < floor,
                                      DriveVisit.removed_at.isnot(None),
                                      DriveVisit.removed_at < cutoff)
              .delete(synchronize_session=False))
    db.session.commit()
    return n


def prune(now: datetime | None = None) -> dict:
    """Run every prune; one failing does not stop the others. Returns the counts."""
    from app import db
    out = {}
    for name, fn in (("jobs", prune_jobs), ("visits", prune_visits)):
        try:
            out[name] = fn(now)
        except Exception:
            db.session.rollback()
            logger.exception("retention: pruning %s failed", name)
            continue
        if out[name]:
            logger.info("retention: removed %d old %s row(s)", out[name], name)
    return out
