"""
Start-up recovery, the background watchdog, and the checks that tell a missed or
failed night from a normal one.

startup_recovery(app, stale_jobs)   (called once by jobs.init_runner)
  * unmounts every dock drive a previous run left mounted (its dirty flag stays,
    so the next mount runs e2fsck -p first);
  * makes the first dock poll treat docked drives as just inserted, so they are
    repaired if needed and synced;
  * warns loudly when the 02:00 refresh hold is still set (ERROR when the restore
    that set it was interrupted): it is never cleared silently, because a person
    may still be in the middle of a recovery;
  * schedules a catch-up of the daily sync when its last run is overdue (the app
    was down at DAILY_SYNC_TIME).

Watchdog thread (every WATCHDOG_SECONDS):
  * restarts the job worker thread if it died (ERROR event);
  * restarts the scheduler if it stopped or its dock poll has not run for a long
    time (ERROR event, and a DOWN push to Uptime Kuma: the heartbeat lives in the
    scheduler, so Kuma would otherwise only notice by its push timeout);
  * warns once about a job running longer than JOB_STUCK_HOURS (LONG_JOB_HOURS for
    encrypting or re-keying a drive, which rewrites the whole device).

refresh_problem(app) reads the refresh log: after REFRESH_EXPECTED_BY (03:15
local) today's 02:00 run must have started, and after REFRESH_MAX_RUNNING
(08:00) it must have finished. daily_sync_overdue(app) says whether the daily
sync missed its slot.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, time as dtime, timedelta, timezone

logger = logging.getLogger(__name__)

WATCHDOG_SECONDS = 60
POLL_STALL_SECONDS = 600           # no dock poll for this long = the scheduler is stuck
CATCHUP_DELAY_SECONDS = 90         # let the first polls see the dock before a catch-up sync
REFRESH_EXPECTED_BY = dtime(3, 15)
REFRESH_MAX_RUNNING = dtime(8, 0)
DAILY_GRACE = timedelta(hours=2)   # health: the daily sync is overdue this long after its slot
LAST_DAILY_KEY = "last_daily_sync_at"

_thread: threading.Thread | None = None
_stop = threading.Event()
_stuck_reported: set[int] = set()
_sched_acted_at: float | None = None   # monotonic time of the last scheduler restart for a problem
LONG_JOB_KINDS = ("encrypt", "rekey")  # read and rewrite the whole drive: hours, legitimately
LONG_JOB_HOURS = 48                    # the helper's own limit for them (CRYPT_LONG_TIMEOUT)
_now = datetime.now                # host local time (tests pin it)


# ── Daily sync bookkeeping ───────────────────────────────────────────────

def _daily_hm(app) -> tuple[int, int]:
    from app.services.scheduler import _hm
    return _hm(app.config.get("DAILY_SYNC_TIME"), "03:30")


def last_slot(app, now: datetime | None = None) -> datetime:
    """The most recent DAILY_SYNC_TIME (host local time) at or before ``now``."""
    now = now or _now()
    h, m = _daily_hm(app)
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def _local_to_utc_naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def last_daily_run() -> datetime | None:
    """When the daily sync last ran (naive UTC), from the app's state table."""
    from app.models import get_state
    raw = get_state(LAST_DAILY_KEY)
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def record_daily_run() -> None:
    from app.models import set_state
    set_state(LAST_DAILY_KEY, datetime.utcnow().replace(microsecond=0).isoformat())


def daily_sync_missed(app, now: datetime | None = None) -> bool:
    """The last daily slot has passed and no daily sync ran since (catch-up needed)."""
    last = last_daily_run()
    slot = _local_to_utc_naive(last_slot(app, now))
    return last is None or last < slot


def daily_sync_overdue(app, now: datetime | None = None) -> str | None:
    """Health problem: a daily sync ran before, but none since the last slot (+grace)."""
    last = last_daily_run()
    if last is None:
        return None
    now = now or _now()
    slot = last_slot(app, now)
    if now - slot < DAILY_GRACE:
        slot = last_slot(app, slot - timedelta(minutes=1))
    if last < _local_to_utc_naive(slot):
        return f"daily sync has not run since {last:%Y-%m-%d %H:%M} UTC (missed {slot:%Y-%m-%d %H:%M})"
    return None


def catch_up_daily(app) -> bool:
    """Run the daily sync now if its last slot was missed. Returns True if it ran."""
    from app.services import scheduler
    from app.services.events import event
    if not daily_sync_missed(app):
        return False
    last = last_daily_run()
    event("WARNING", "DAILY_SYNC_CATCHUP",
          "the daily sync did not run at its time (321Backup was not running); running it now"
          + (f" (last run {last:%Y-%m-%d %H:%M} UTC)" if last else ""))
    scheduler.daily_sync(app)
    return True


# ── Refresh log check ────────────────────────────────────────────────────

def refresh_problem(app, now: datetime | None = None) -> tuple[str, str] | None:
    """(level, message) when today's 02:00 refresh failed, did not run or did not finish;
    None when it is fine, still expected, or deliberately held."""
    from app.services import restore, source
    now = now or _now()
    if now.time() < REFRESH_EXPECTED_BY:
        return None
    path = app.config.get("REFRESH_LOG") or ""
    today = now.date().isoformat()
    if not path or not os.access(path, os.R_OK):
        if path and os.path.exists(path):
            return "WARNING", (f"cannot read the refresh log {path}; the 02:00 run cannot be checked "
                               "(no read access for the service user: logrotate's 'create' drops the ACL "
                               "install.sh set; re-run sudo ./install.sh, see docs/OPERATIONS.md)")
        return None
    try:
        status = source.refresh_log_statuses(app).get(today)
    except Exception as exc:          # unreadable log: say so, do not crash health()
        return "WARNING", f"cannot read the refresh log: {exc}"
    try:
        held = restore.hold_status(app).get("on")
    except Exception:
        held = False
    if status == "failed":
        return "ERROR", f"today's 02:00 refresh failed (ERROR in {path})"
    if status == "running" and now.time() >= REFRESH_MAX_RUNNING:
        return "ERROR", f"today's 02:00 refresh started but never finished (no '=== refresh done' in {path})"
    if status is None:
        if held:
            return None
        return "ERROR", f"today's 02:00 refresh did not run (no 'refresh start' for {today} in {path})"
    return None


# ── Start-up recovery ────────────────────────────────────────────────────

def startup_recovery(app, stale_jobs=()) -> None:
    from app.services import drive_manager, restore
    from app.services.events import event

    try:
        drive_manager.startup_cleanup(app)
    except Exception:
        logger.exception("start-up cleanup of drive mounts failed")
    drive_manager.mark_startup()

    try:
        hold = restore.hold_status(app)
    except Exception as exc:
        hold = {"on": False}
        logger.warning("cannot read the hold flag at start-up: %s", exc)
    if hold.get("on"):
        holders = [j for j in stale_jobs if j.kind == "restore" and j.params_dict.get("hold")]
        if holders:
            event("ERROR", "HOLD_LEFT_SET",
                  f"restore job #{holders[0].id} was interrupted while it held the 02:00 refresh. The hold is "
                  f"STILL SET ({hold.get('reason') or 'no reason'}): release it on the dashboard once the "
                  "recovery is finished, or the test databases are never refreshed")
        else:
            event("WARNING", "HOLD_STILL_SET",
                  f"the 02:00 refresh is still held ({hold.get('reason') or 'no reason'}, since "
                  f"{hold.get('since') or '?'}); release it on the dashboard when it is no longer needed")
    # The daily-sync catch-up is scheduled by start(), once the scheduler runs.


# ── Watchdog thread ──────────────────────────────────────────────────────

def check_once(app) -> list[str]:
    """One watchdog pass. Returns what it found (for tests and the log)."""
    global _sched_acted_at
    import time
    from app.services import jobs, kuma, scheduler
    from app.services.events import event

    found: list[str] = []
    if jobs.ensure_worker(app):
        msg = "the job worker thread had stopped; a new one was started"
        found.append(msg)
        event("ERROR", "WATCHDOG_WORKER_RESTARTED", msg)
    problem = scheduler.problem()
    if not problem:
        _sched_acted_at = None
    elif (problem.startswith(scheduler.POLL_STALL_PROBLEM) and _sched_acted_at is not None
          and time.monotonic() - _sched_acted_at < POLL_STALL_SECONDS):
        # A hung dock poll outlives a scheduler restart (it holds the poll lock): it stays
        # a health problem, but is restarted and reported again only every POLL_STALL_SECONDS.
        found.append(problem)
    else:
        _sched_acted_at = time.monotonic()
        found.append(problem)
        event("ERROR", "WATCHDOG_SCHEDULER", f"{problem}; restarting it")
        try:
            with app.app_context():
                kuma.push(app, "down", f"321Backup scheduler problem: {problem}")
        except Exception:
            pass
        try:
            scheduler.restart(app)
        except Exception:
            logger.exception("scheduler restart failed")
    try:
        with app.app_context():
            found.extend(_stuck_jobs(app))
    except Exception:
        logger.exception("watchdog: stuck-job check failed")
    try:
        from app.services import terminal
        msg = terminal.check(app)          # the SSH status readout: restarted when it should run but does not
        if msg:
            found.append(msg)
    except Exception:
        logger.exception("watchdog: status readout check failed")
    return found


def stuck_job_hours(app) -> int:
    try:
        return max(1, int(app.config.get("JOB_STUCK_HOURS", 6)))
    except (TypeError, ValueError):
        return 6


def stuck_jobs(app) -> list:
    """Jobs running longer than JOB_STUCK_HOURS; encrypting or re-keying a drive reads and
    rewrites all of it (hours on a large drive over USB), so those get LONG_JOB_HOURS."""
    from app import db
    from app.models import Job
    now = datetime.utcnow()
    hours = stuck_job_hours(app)
    normal = now - timedelta(hours=hours)
    long_ = now - timedelta(hours=max(LONG_JOB_HOURS, hours))
    return Job.query.filter(
        Job.status == "running", Job.started_at.isnot(None),
        db.or_(db.and_(Job.kind.notin_(LONG_JOB_KINDS), Job.started_at < normal),
               db.and_(Job.kind.in_(LONG_JOB_KINDS), Job.started_at < long_))).all()


def _stuck_jobs(app) -> list[str]:
    from app.services.events import event
    out = []
    for j in stuck_jobs(app):
        if j.id in _stuck_reported:
            continue
        _stuck_reported.add(j.id)
        msg = (f"{j.kind} job #{j.id}" + (f" on {j.drive.name}" if j.drive else "")
               + f" has been running since {j.started_at:%Y-%m-%d %H:%M} UTC; it may be hung ")
        if j.kind in LONG_JOB_KINDS:
            # Killing cryptsetup mid-way loses hours of progress: never suggest a restart.
            msg += ("(a dead USB device). Check the drive's activity light and the job log before "
                    "cancelling it; do not restart 321backup while it runs")
        else:
            msg += ("(a dead USB device or a stuck pg_restore). Cancel it on its job page, "
                    "or restart 321backup")
        out.append(msg)
        event("WARNING", "JOB_STUCK", msg, job=j.id)
    return out


def _loop(app) -> None:
    while not _stop.wait(WATCHDOG_SECONDS):
        try:
            # event() needs an app context to store its row (else it reaches syslog only);
            # a fresh one per pass also drops the session each time.
            with app.app_context():
                check_once(app)
        except Exception:
            logger.exception("watchdog pass failed")


def start(app) -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(app,), name="321backup-watchdog", daemon=True)
    _thread.start()
    try:
        with app.app_context():
            if daily_sync_missed(app):
                from app.services import scheduler
                run_at = datetime.now(timezone.utc) + timedelta(seconds=CATCHUP_DELAY_SECONDS)
                scheduler.schedule_once(app, run_at, catch_up_daily, [app])
    except Exception:
        logger.exception("could not schedule the daily sync catch-up")

