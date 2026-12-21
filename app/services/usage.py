"""
Drive usage: where each SSD has been, what it has been through, and keeping its sync
going until it is up to date.

Presence history
    The dock poll (drive_manager._poll) calls ``on_inserted`` / ``on_removed``. Each stay
    in the dock is one DriveVisit row; ``Drive.removed_at`` says when the drive last left.
    The insert/remove events say how long the drive was away / in the dock, e.g.
    ``DRIVE_INSERTED drive=Blue-1 away_s=281520 Blue-1 inserted (bay 2) after 3 days 6 hours away``.
    ``check_away`` warns once per absence (DRIVE_AWAY_LONG) when a drive has been gone
    longer than DRIVE_AWAY_WARN_DAYS.

Track record
    ``drive_record`` sums up one drive from its jobs and visits: syncs, scrubs, recovery
    tests (verify restores), recovery drills (suffix restores, nothing replaced), real
    recoveries (replace restores), failures and early removals.

Sync retries
    ``after_sync`` (called at the end of every sync job) plans the next automatic retry
    when a sync ended ``partial`` or ``failed`` for a reason another try can fix, with a
    doubling wait (SYNC_RETRY_MINUTES, 2×, … capped at 60 min) and at most SYNC_RETRY_MAX
    tries in a row. ``retry_due`` (scheduler, every minute) queues the due retries. The
    plan is stored on the Drive row, so it survives a restart. Every step goes to syslog:
    SYNC_RETRY_SCHEDULED (WARNING), SYNC_RETRY_GAVE_UP (ERROR), SYNC_RECOVERED (INFO).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

RETRY_CAP_MINUTES = 60


# ── Formatting ───────────────────────────────────────────────────────────

def human_duration(seconds, parts: int = 2) -> str:
    """281520 → '3 days 6 hours'; 125 → '2 minutes'; None → '—'."""
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 60:
        return "less than a minute"
    units = (("day", 86400), ("hour", 3600), ("minute", 60))
    out = []
    for name, size in units:
        n, s = divmod(s, size)
        if n:
            out.append(f"{n} {name}{'' if n == 1 else 's'}")
        elif out:
            break                       # "3 days 6 hours", never "3 days 0 hours 5 minutes"
        if len(out) == parts:
            break
    return " ".join(out)


def _bay(bay) -> str:
    return f" (bay {bay})" if bay else ""


# ── Presence history (called by the dock poll, inside its transaction) ──

def open_visit(drive_id: int):
    from app.models import DriveVisit
    return (DriveVisit.query.filter(DriveVisit.drive_id == drive_id, DriveVisit.removed_at.is_(None))
            .order_by(DriveVisit.id.desc()).first())


def on_inserted(drive, now: datetime, bay=None) -> int | None:
    """Open a visit for a drive that just came in. Returns how long it was away (s) or None.
    Does not commit (the poll does)."""
    from app import db
    from app.models import DriveVisit
    away = None
    left = drive.removed_at
    if left is None:
        last = (DriveVisit.query.filter(DriveVisit.drive_id == drive.id, DriveVisit.removed_at.isnot(None))
                .order_by(DriveVisit.removed_at.desc()).first())
        left = last.removed_at if last is not None else None
    if left is not None and now >= left:
        away = int((now - left).total_seconds())
    for v in DriveVisit.query.filter(DriveVisit.drive_id == drive.id, DriveVisit.removed_at.is_(None)).all():
        v.removed_at = left or now           # a visit left open by a crash: close it
    db.session.add(DriveVisit(drive_id=drive.id, inserted_at=now, bay=bay, away_before_s=away))
    drive.removed_at = None
    drive.away_alerted_at = None
    return away


def ensure_visit(drive, now: datetime, bay=None) -> None:
    """A present drive with no open visit (registered while in the dock, an upgrade from a
    version without history, a start-up scan): open one, without an away time."""
    from app import db
    from app.models import DriveVisit
    if open_visit(drive.id) is None:
        db.session.add(DriveVisit(drive_id=drive.id, inserted_at=drive.inserted_at or now, bay=bay))
        drive.removed_at = None


def on_removed(drive, now: datetime, unsafe: str | None = None) -> int | None:
    """Close the drive's visit. Returns how long it was in the dock (s) or None."""
    v = open_visit(drive.id)
    stay = None
    if v is not None:
        v.removed_at = now
        v.removal = "unsafe" if unsafe else "safe"
        v.removal_detail = (unsafe or "")[:1000] or None
        stay = max(0, int((now - v.inserted_at).total_seconds()))
    elif drive.inserted_at is not None and now >= drive.inserted_at:
        stay = int((now - drive.inserted_at).total_seconds())
    drive.removed_at = now
    drive.away_alerted_at = None
    return stay


def inserted_message(drive, away_s) -> str:
    msg = f"{drive.name} inserted{_bay(drive.bay)}"
    if away_s is not None:
        msg += f" after {human_duration(away_s)} away"
    return msg


def removed_message(drive, stay_s) -> str:
    msg = f"{drive.name} removed"
    if stay_s is not None:
        msg += f" after {human_duration(stay_s)} in the dock"
    return msg


def away_since(drive) -> datetime | None:
    """When an absent drive left the dock (None while present or never seen)."""
    if drive.present:
        return None
    return drive.removed_at or drive.last_seen


def away_seconds(drive, now: datetime | None = None) -> int | None:
    since = away_since(drive)
    if since is None:
        return None
    return max(0, int(((now or datetime.utcnow()) - since).total_seconds()))


def away_warn_days(app) -> int:
    try:
        return max(0, int(app.config.get("DRIVE_AWAY_WARN_DAYS", 14)))
    except (TypeError, ValueError):
        return 14


def long_away(app, drive, now: datetime | None = None) -> bool:
    days = away_warn_days(app)
    secs = away_seconds(drive, now)
    return bool(days) and secs is not None and secs >= days * 86400


def check_away(app, now: datetime | None = None) -> int:
    """Send DRIVE_AWAY_LONG once per absence for drives gone longer than the limit."""
    from app import db
    from app.models import Drive
    from app.services.events import event
    now = now or datetime.utcnow()
    n = 0
    for d in Drive.query.filter(Drive.present.is_(False), Drive.away_alerted_at.is_(None)).all():
        if long_away(app, d, now):
            d.away_alerted_at = now
            db.session.commit()
            event("WARNING", "DRIVE_AWAY_LONG",
                  f"{d.name} has not been in the dock for {human_duration(away_seconds(d, now))} "
                  f"(limit {away_warn_days(app)} days). Bring it back so it gets the newest nights.",
                  drive=d.name, away_s=away_seconds(d, now))
            n += 1
    return n


def offsite_warn_days(app) -> int:
    return _cfg_int(app, "OFFSITE_WARN_DAYS", 7, 0)


def offsite_problem(app, now: datetime | None = None) -> tuple[str, str] | None:
    """(short, message) when the drives are not being rotated out: the newest good night
    on any drive away from the dock (off-site) is more than OFFSITE_WARN_DAYS old, or
    every drive has been in the dock that long. None with fewer than two drives (one
    cannot rotate) or OFFSITE_WARN_DAYS = 0."""
    from sqlalchemy import func
    from app import db
    from app.models import Drive, DriveNight, DriveVisit
    days = offsite_warn_days(app)
    if not days:
        return None
    drives = Drive.query.all()
    if len(drives) < 2:
        return None
    now = now or datetime.utcnow()
    hint = ("Take the up-to-date drive off-site (\"Which drive do I take?\" on the dashboard) "
            "and bring the other one back.")
    away = [d.id for d in drives if not d.present]
    if away:
        newest = (db.session.query(func.max(DriveNight.night))
                  .filter(DriveNight.drive_id.in_(away), DriveNight.status == "ok").scalar())
        if newest is None:
            return ("no good copy off-site",
                    f"The drives away from the dock hold no good night (warning after {days} days "
                    f"without a fresh copy off-site). {hint}")
        age = (datetime.now().date() - newest).days
        if age <= days:
            return None
        return (f"off-site copy {age} days old",
                f"The newest night on a drive away from the dock is {newest.isoformat()}, {age} days old "
                f"(warning after {days} days). {hint}")
    last_out = db.session.query(func.max(DriveVisit.removed_at)).scalar()
    since = last_out or min((d.inserted_at or d.first_seen or now) for d in drives)
    if now - since < timedelta(days=days):
        return None
    return ("no drive off-site",
            f"Every drive has been in the dock for {human_duration((now - since).total_seconds(), 1)} "
            f"(warning after {days} days), so no copy is off-site. {hint}")


# ── Track record ─────────────────────────────────────────────────────────

def _restore_kind(job) -> str | None:
    """verify_restore → 'test'; restore in suffix mode → 'drill' (simulated recovery,
    nothing replaced); restore in replace mode → 'real'."""
    if job.kind == "verify_restore":
        return "test"
    if job.kind == "restore":
        return "real" if job.params_dict.get("mode") == "replace" else "drill"
    return None


def drive_record(drive, recent_failures: int = 10) -> dict:
    """What this drive has been through (jobs + visits). Counts come from grouped queries,
    so this stays cheap however many jobs the drive has had."""
    from sqlalchemy import func
    from app import db
    from app.models import DriveVisit, Job

    now = datetime.utcnow()
    counts: dict[tuple[str, str], int] = {}
    for kind, status, n in (db.session.query(Job.kind, Job.status, func.count(Job.id))
                            .filter(Job.drive_id == drive.id).group_by(Job.kind, Job.status)):
        counts[(kind, status)] = n

    def tally(kind):
        ok = counts.get((kind, "ok"), 0) + counts.get((kind, "warning"), 0)
        bad = counts.get((kind, "failed"), 0)
        return {"ok": ok, "failed": bad, "total": ok + bad}

    rec = {k: {"ok": 0, "failed": 0, "last_ok": None, "last_ok_job": None, "last_failed": None}
           for k in ("test", "drill", "real")}
    for j in (Job.query.filter(Job.drive_id == drive.id, Job.kind.in_(("verify_restore", "restore")),
                               Job.status.in_(("ok", "warning", "failed")))
              .order_by(Job.id.desc())):
        r = rec[_restore_kind(j)]
        when = j.finished_at or j.created_at
        if j.status == "failed":
            r["failed"] += 1
            r["last_failed"] = r["last_failed"] or _iso(when)
        else:
            r["ok"] += 1
            if r["last_ok"] is None:
                r["last_ok"], r["last_ok_job"] = _iso(when), j.id

    failed_q = Job.query.filter(Job.drive_id == drive.id, Job.status == "failed")
    fail_count = sum(n for (k, st), n in counts.items() if st == "failed")
    fail_30d = failed_q.filter(Job.created_at >= now - timedelta(days=30)).count()
    failures = [{"job_id": j.id, "kind": j.kind, "trigger": j.trigger,
                 "at": _iso(j.finished_at or j.created_at), "summary": j.summary or ""}
                for j in failed_q.order_by(Job.id.desc()).limit(recent_failures)] if recent_failures else []

    visits = DriveVisit.query.filter(DriveVisit.drive_id == drive.id)
    n_visits = visits.count()
    trip_n, trip_avg, trip_max = (db.session.query(func.count(DriveVisit.away_before_s),
                                                   func.avg(DriveVisit.away_before_s),
                                                   func.max(DriveVisit.away_before_s))
                                  .filter(DriveVisit.drive_id == drive.id,
                                          DriveVisit.away_before_s.isnot(None)).one())
    unsafe = visits.filter(DriveVisit.removal == "unsafe").count()
    cur = open_visit(drive.id) if drive.present else None
    in_since = cur.inserted_at if cur else (drive.inserted_at if drive.present else None)
    return {
        "visits": n_visits,
        "trips": trip_n or 0,
        "avg_trip_s": int(trip_avg) if trip_avg is not None else None,
        "longest_trip_s": trip_max,
        "unsafe_removals": unsafe,
        "in_dock_since": _iso(in_since),
        "in_dock_s": max(0, int((now - in_since).total_seconds())) if in_since else None,
        "away_since": _iso(away_since(drive)),
        "away_s": away_seconds(drive, now),
        "syncs": tally("sync"),
        "scrubs": tally("scrub"),
        "recovery": rec,
        "recovered_ok": any(rec[k]["ok"] for k in rec),
        "failed_jobs": fail_count,
        "failed_jobs_30d": fail_30d,
        "recent_failures": failures,
    }


def visit_history(drive_id: int, limit: int = 50) -> list[dict]:
    from app.models import DriveVisit
    return [v.to_dict() for v in DriveVisit.query.filter(DriveVisit.drive_id == drive_id)
            .order_by(DriveVisit.inserted_at.desc(), DriveVisit.id.desc()).limit(limit)]


def _iso(dt):
    return dt.isoformat() + "Z" if dt else None


# ── Sync retries ─────────────────────────────────────────────────────────

def _cfg_int(app, key, default, lo):
    try:
        return max(lo, int(app.config.get(key, default)))
    except (TypeError, ValueError):
        return default


def retry_delay_minutes(app, attempt: int) -> int:
    """Wait before retry number ``attempt`` (1-based): base, 2×base, 4×base, … ≤ 60 min."""
    base = _cfg_int(app, "SYNC_RETRY_MINUTES", 2, 1)
    return min(max(base, RETRY_CAP_MINUTES), base * 2 ** max(0, attempt - 1))


def start_streak(drive_id: int, trigger: str | None) -> None:
    """A sync not started by a retry (manual, insert, daily schedule) begins a new streak."""
    from app import db
    from app.models import Drive
    if trigger == "retry":
        return
    d = db.session.get(Drive, drive_id)
    if d is not None and (d.sync_retry_count or d.sync_retry_at):
        d.sync_retry_count = 0
        d.sync_retry_at = None
        db.session.commit()


def after_sync(app, drive_id: int, status: str | None, *, retryable: bool, reason: str = "",
               trigger: str | None = None) -> None:
    """Record the outcome of a sync and plan (or drop) the next automatic retry. Commits.
    ``status`` is the drive's last_sync_status ('ok', 'partial', 'failed', 'skipped') or
    None for a cancelled sync."""
    from app import db
    from app.models import Drive
    from app.services.events import event

    d = db.session.get(Drive, drive_id)
    if d is None:
        return
    count = d.sync_retry_count or 0
    if status in ("ok", "skipped"):
        if count and status == "ok":
            event("INFO", "SYNC_RECOVERED",
                  f"{d.name} is up to date again after {count} automatic retr{'y' if count == 1 else 'ies'}",
                  drive=d.name)
        d.sync_retry_count = 0
        d.sync_retry_at = None
        d.sync_retry_reason = None
        db.session.commit()
        return
    if status is None:                       # cancelled by a person: stop retrying
        d.sync_retry_at = None
        db.session.commit()
        return
    d.sync_retry_reason = (reason or status)[:1000]
    if not retryable or not app.config.get("SYNC_RETRY_ENABLED", True):
        d.sync_retry_at = None
        db.session.commit()
        return
    limit = _cfg_int(app, "SYNC_RETRY_MAX", 10, 1)
    if count >= limit:
        d.sync_retry_at = None
        db.session.commit()
        event("ERROR", "SYNC_RETRY_GAVE_UP",
              f"{d.name}: sync still {status} after {count} automatic retries; giving up until the next "
              f"daily sync, a re-insert or a manual sync. Last problem: {reason[:300]}",
              drive=d.name, retries=count)
        return
    count += 1
    wait = retry_delay_minutes(app, count)
    d.sync_retry_count = count
    d.sync_retry_at = datetime.utcnow() + timedelta(minutes=wait)
    db.session.commit()
    event("WARNING", "SYNC_RETRY_SCHEDULED",
          f"{d.name}: sync ended {status} ({reason[:300]}); retry {count}/{limit} in {wait} min",
          drive=d.name, retry=count, of=limit, wait_min=wait, trigger=trigger)


# Jobs that must use a drive before any sync does (repair after an unclean removal, its
# key check, an interrupted encryption): a due retry waits until they are done.
RETRY_WAITS_FOR = ("repair", "fsck", "keys", "encrypt", "rekey", "erase")


def retry_due(app, now: datetime | None = None) -> list[int]:
    """Queue the automatic retries that are due. Returns the job ids queued."""
    from app import db
    from app.models import Drive
    from app.services import drive_manager, jobs

    now = now or datetime.utcnow()
    if not app.config.get("SYNC_RETRY_ENABLED", True):
        return []
    queued = []
    due = Drive.query.filter(Drive.sync_retry_at.isnot(None), Drive.sync_retry_at <= now).all()
    if not due:
        return queued
    # Just back in the dock: the insert path queues its repair / key job first, then
    # a sync, after the settle delay (a retry queued now would run before them).
    settle = timedelta(seconds=max(0, drive_manager._int_setting(app, "INSERT_SETTLE_SECONDS", 30)) + 15)
    from app.models import Job
    first = {j.drive_id for j in Job.query.filter(Job.kind.in_(RETRY_WAITS_FOR),
                                                  Job.status.in_(("queued", "running")),
                                                  Job.drive_id.isnot(None))}
    if drive_manager._startup_recovering or drive_manager._startup_scan:
        return queued                        # the start-up scan queues repairs first
    for d in due:
        if not d.present or drive_manager.is_ambiguous(d):
            continue                         # an insert starts a new streak anyway
        if d.inserted_at is not None and now - d.inserted_at < settle:
            continue
        if d.id in first:
            continue                         # a repair or key job runs first; retry after it
        if (d.unsafe_removal_at or (d.crypt_pending and d.encrypted)) and d.inserted_at is not None \
                and now - d.inserted_at < 2 * settle:
            # The insert path is about to queue the repair / encryption job (then a sync).
            # Not for ever: if that job failed, the retry goes ahead (mounting repairs a
            # dirty filesystem; a crypt-pending drive is refused and the job log says why).
            continue
        try:
            # Cleared in submit()'s own commit, so a failed submit keeps the retry due.
            d.sync_retry_at = None
            job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id},
                              trigger="retry")
        except Exception:
            db.session.rollback()
            logger.exception("sync retry for drive %s could not be queued", d.id)
            continue
        if not getattr(job, "deduped", False):
            queued.append(job.id)
            logger.info("sync retry %s for %s queued as job %s", d.sync_retry_count, d.name, job.id)
        else:
            db.session.commit()
    return queued


def tick(app) -> None:
    """Scheduler job (every minute): queue due sync retries, warn about long absences."""
    try:
        retry_due(app)
    except Exception:
        from app import db
        db.session.rollback()
        logger.exception("sync retry check failed")
    check_away(app)
