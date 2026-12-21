"""
Background schedule (APScheduler 3, BackgroundScheduler, host local time).

Jobs (ids are stable; ``reschedule`` replaces them in place):

  drive_poll       every DRIVE_POLL_SECONDS     drive_manager.poll(app)
  daily_sync       cron DAILY_SYNC_TIME         queue a source check, then a sync job per present drive
  weekly_verify    cron VERIFY_DAY VERIFY_TIME  queue a verify restore (only while VERIFY_ENABLED)
  kuma_heartbeat   every KUMA_HEARTBEAT_MINUTES kuma.heartbeat(app)
  events_trim      daily 04:10                  events.trim_events(), events.trim_job_logs(),
                                                health.trim_snapshots(), retention.prune()
  smart_daily      cron SMART_DAILY_TIME        queue a SMART reading of every drive in the dock
                                                (only while SMART_ENABLED)
  drive_usage      every minute                 usage.tick(app): queue due automatic sync retries,
                                                warn once about drives away too long
  ntfy_check       every minute                 ntfy.check(app): send new / still open / resolved
                                                critical problems to the ntfy topic (when set)

Scheduled functions only *queue* jobs (the single job worker does the disk and
database work), so they return quickly. Every call runs inside an app context
and logs exceptions instead of raising them. ``schedule_once`` adds one-shot
date jobs (drive_manager uses it for the settle delay after a drive insert).

Runs in exactly one process (gunicorn --workers 1). Cron times are host local
time: the zone is taken from $TZ, the /etc/localtime symlink or /etc/timezone, in
that order (libc's own order, which the watchdog's naive local times follow; a stale
/etc/timezone left by an upgrade must not win), DST-aware, falling back to the
current fixed UTC offset.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_app = None
_lock = threading.Lock()
_last_poll: float | None = None      # monotonic time of the last dock poll (watchdog)

JOB_IDS = ("drive_poll", "daily_sync", "weekly_verify", "kuma_heartbeat", "events_trim", "smart_daily")
# drive_usage and ntfy_check (every minute) are not in JOB_IDS: next_runs() feeds the dashboard's schedule list.
USAGE_TICK_SECONDS = 60
NTFY_CHECK_SECONDS = 60
EVENTS_TRIM_TIME = (4, 10)
DAILY_MISFIRE_GRACE = 3600
INTERVAL_MISFIRE_GRACE = 60


# ── Time zone ────────────────────────────────────────────────────────────

def _local_tz():
    """The host's local zone, DST-aware when its IANA name can be found."""
    try:
        from zoneinfo import ZoneInfo
        candidates = []
        tz_env = (os.environ.get("TZ") or "").lstrip(":").strip()
        if tz_env:
            candidates.append(tz_env)
        localtime = None
        try:
            target = os.path.realpath("/etc/localtime")
            marker = "/zoneinfo/"
            if marker in target:
                localtime = target.split(marker, 1)[1]
                for prefix in ("posix/", "right/"):
                    if localtime.startswith(prefix):
                        localtime = localtime[len(prefix):]
                candidates.append(localtime)
        except OSError:
            pass
        try:
            with open("/etc/timezone", encoding="utf-8") as f:
                etc_tz = f.read().strip()
            candidates.append(etc_tz)
            if localtime and etc_tz and etc_tz != localtime and _zone_differs(etc_tz, localtime):
                logger.warning("/etc/timezone (%s) disagrees with /etc/localtime (%s); using localtime",
                               etc_tz, localtime)
        except OSError:
            pass
        libc_offset = datetime.now().astimezone().utcoffset()
        for name in candidates:
            if not name or name.startswith("/") or ".." in name:
                continue
            try:
                zone = ZoneInfo(name)
            except Exception:
                continue
            # The watchdog and the 02:00 cron use libc local time: never disagree with it.
            if datetime.now(zone).utcoffset() != libc_offset:
                logger.warning("time zone %s does not match the host's local time; skipped", name)
                continue
            return zone
    except ImportError:
        pass
    fixed = datetime.now().astimezone().tzinfo
    logger.warning("could not find the host's time zone name (TZ, /etc/localtime, /etc/timezone); "
                   "using the fixed offset %s: after the next daylight-saving change the scheduled "
                   "times are an hour off until 321backup is restarted", fixed)
    return fixed


def _zone_differs(a: str, b: str) -> bool:
    """Two zone names that are not aliases of each other (US/Eastern vs America/New_York
    are the same zone): compared by their offsets across a year."""
    try:
        from zoneinfo import ZoneInfo
        za, zb = ZoneInfo(a), ZoneInfo(b)
    except Exception:
        return True
    year = datetime.now().year
    probes = [datetime(year, m, 15, 12) for m in range(1, 13)]
    return any(za.utcoffset(t) != zb.utcoffset(t) for t in probes)


# ── Helpers ──────────────────────────────────────────────────────────────

def _hm(value, default: str) -> tuple[int, int]:
    try:
        h, m = str(value or default).split(":", 1)
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (TypeError, ValueError):
        pass
    h, m = default.split(":")
    return int(h), int(m)


def _int(app, key: str, default: int, lo: int) -> int:
    try:
        return max(lo, int(app.config.get(key, default)))
    except (TypeError, ValueError):
        return default


def _call(app, name: str, fn, *args) -> None:
    """Run ``fn(*args)`` inside an app context; log, never raise."""
    try:
        with app.app_context():
            from app import db
            try:
                fn(*args)
            except Exception:
                db.session.rollback()
                logger.exception("scheduled task %s failed", name)
            finally:
                db.session.remove()
    except Exception:
        logger.exception("scheduled task %s could not run", name)


# ── Scheduled task bodies ────────────────────────────────────────────────

def _drive_poll(app) -> None:
    global _last_poll
    import time
    from app.services import drive_manager
    # Count only a pass that really ran: poll() returns at once while an earlier poll
    # holds its lock, and a poll hung on a dead USB mount must keep the watchdog alarm on.
    if drive_manager._poll_lock.locked() or drive_manager._startup_recovering:
        return
    drive_manager.poll(app)
    _last_poll = time.monotonic()


def daily_sync(app) -> None:
    """Queue a source check, then one sync job per present drive (trigger 'schedule').

    Also: records the run (the start-up catch-up and health() use it), reports a failed
    or missing 02:00 refresh, refuses drives whose identity is in doubt (a clone in the
    dock), and says so when a drive's sync could not be queued because an earlier job
    for it is still running."""
    from app import db
    from app.models import Drive
    from app.services import drive_manager, jobs, watchdog
    from app.services.events import event

    try:
        rp = watchdog.refresh_problem(app)
    except Exception:
        logger.exception("refresh log check failed")
        rp = None
    if rp:
        event(rp[0], "REFRESH_PROBLEM", rp[1])
    failed = 0
    try:
        jobs.submit("source_check", "source.run_source_check", params={}, trigger="schedule")
    except Exception as exc:
        db.session.rollback()
        failed += 1
        logger.exception("daily sync: source check could not be queued")
        event("ERROR", "DAILY_SYNC", f"daily sync: the source check could not be queued: {exc}")
    drives = Drive.query.filter(Drive.present.is_(True)).order_by(Drive.name).all()
    usable = []
    for d in drives:
        if drive_manager.is_ambiguous(d):
            event("WARNING", "DAILY_SYNC", f"daily sync: {d.name} skipped, two devices in the dock carry its "
                  "filesystem (remove the copy)", drive=d.name)
            continue
        name = d.name
        try:
            job = jobs.submit("sync", "sync.run_sync", drive_id=d.id, params={"drive_id": d.id},
                              trigger="schedule")
        except Exception as exc:
            # One failed queue (e.g. the database locked past busy_timeout) must not cost
            # the drives after it their night.
            db.session.rollback()
            failed += 1
            logger.exception("daily sync for %s could not be queued", name)
            event("ERROR", "DAILY_SYNC", f"daily sync for {name} could not be queued: {exc}", drive=name)
            continue
        usable.append(d)
        if getattr(job, "deduped", False) and job.status == "running":
            event("WARNING", "DAILY_SYNC",
                  f"daily sync for {d.name} not queued: job #{job.id} ({job.trigger}) is still running since "
                  f"{job.started_at:%Y-%m-%d %H:%M} UTC" if job.started_at else
                  f"daily sync for {d.name} not queued: job #{job.id} is still running", drive=d.name, job=job.id)
    drives = usable
    if drives:
        event("INFO", "DAILY_SYNC", f"daily sync queued for {len(drives)} drive(s)",
              drives=",".join(d.name for d in drives))
    elif not failed:
        event("WARNING", "DAILY_SYNC", "daily sync: no 321Backup drive in the dock")
    # Recorded only once everything was queued: an unrecorded run keeps the start-up
    # catch-up and health's "daily sync overdue" on it.
    if not failed:
        watchdog.record_daily_run()


def weekly_verify(app) -> None:
    """Queue the weekly verify restore when enabled."""
    if not app.config.get("VERIFY_ENABLED", True):
        return
    from app.services import jobs
    jobs.submit("verify_restore", "restore.run_verify_restore", params={}, trigger="schedule")


def _kuma_heartbeat(app) -> None:
    from app.services import kuma
    kuma.heartbeat(app)


def _events_trim(app) -> None:
    from app.services.events import trim_events, trim_job_logs
    n = trim_events()
    if n:
        logger.info("events: trimmed %d old row(s)", n)
    n = trim_job_logs()
    if n:
        logger.info("job logs: removed %d line(s) of jobs that finished long ago", n)
    from app.services import health
    n = health.trim_snapshots()
    if n:
        logger.info("drive health: thinned out %d old reading(s)", n)
    from app.services import retention
    retention.prune()


def _drive_usage(app) -> None:
    from app.services import usage
    usage.tick(app)


def _ntfy_check(app) -> None:
    from app.services import ntfy
    ntfy.check(app)


def smart_daily(app) -> None:
    """Queue a SMART reading of every registered drive in the dock (health.py)."""
    from app.services import health
    n = health.daily(app)
    logger.info("drive health: daily reading queued for %d drive(s)", n)


# ── Public API ───────────────────────────────────────────────────────────

def get_scheduler() -> BackgroundScheduler | None:
    return _scheduler


def init_scheduler(app) -> BackgroundScheduler:
    """Create and start the scheduler (idempotent) and install the jobs."""
    global _scheduler, _app, _last_poll
    with _lock:
        if _scheduler is not None:
            return _scheduler
        _app = app
        sched = BackgroundScheduler(
            timezone=_local_tz(),
            job_defaults={"coalesce": True, "max_instances": 1,
                          "misfire_grace_time": INTERVAL_MISFIRE_GRACE},
        )
        sched.start()
        _scheduler = sched
        if _last_poll is None:
            import time
            _last_poll = time.monotonic()    # so a first poll that hangs is noticed too
        if not getattr(init_scheduler, "_atexit", False):
            atexit.register(_shutdown)
            init_scheduler._atexit = True
    reschedule(app)
    logger.info("scheduler started (timezone %s)", _scheduler.timezone)
    return _scheduler


POLL_STALL_PROBLEM = "the dock has not been polled"


def problem() -> str | None:
    """Why the scheduler is not doing its work, or None (watchdog)."""
    import time
    sched = _scheduler
    if sched is None:
        return None                      # never started (tests, START_BACKGROUND off)
    if not sched.running:
        return "the scheduler has stopped"
    thread = getattr(sched, "_thread", None)
    if thread is not None and not thread.is_alive():
        return "the scheduler thread has died"
    if poll_stalled():
        return f"{POLL_STALL_PROBLEM} for {int(time.monotonic() - _last_poll)} s"
    return None


def poll_stalled() -> bool:
    """No dock poll has completed for a long time (watchdog)."""
    import time
    if _app is None or _scheduler is None or _last_poll is None:
        return False
    from app.services.watchdog import POLL_STALL_SECONDS
    limit = max(POLL_STALL_SECONDS, 20 * _int(_app, "DRIVE_POLL_SECONDS", 10, 2))
    return time.monotonic() - _last_poll > limit


def restart(app) -> BackgroundScheduler:
    """Throw away a stopped/stuck scheduler and start a fresh one with all jobs, carrying
    over pending one-shot jobs (an insert sync waiting for its settle delay, the start-up
    catch-up, SMART retries). ``_last_poll`` is kept: a dock poll that is still hung
    must keep counting as a problem."""
    global _scheduler
    with _lock:
        old = _scheduler
        _scheduler = None
    pending = []
    if old is not None:
        try:
            pending = [(j.trigger, list(j.args), j.id, j.name)
                       for j in old.get_jobs() if str(j.id).startswith("once-")]
        except Exception:
            logger.exception("could not read the pending one-shot jobs of the old scheduler")
        try:
            old.shutdown(wait=False)
        except Exception:
            pass
    new = init_scheduler(app)
    moved = 0
    for trig, args, jid, name in pending:
        try:
            new.add_job(_call, trig, args=args, id=jid, name=name,
                        misfire_grace_time=DAILY_MISFIRE_GRACE, replace_existing=True)
            moved += 1
        except Exception:
            logger.exception("could not carry over one-shot job %s", jid)
    if pending:
        logger.warning("scheduler restarted; %d of %d pending one-shot job(s) carried over",
                       moved, len(pending))
    return new


def _shutdown() -> None:
    try:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
    except Exception:
        pass


def reschedule(app, key: str | None = None) -> None:
    """(Re)install every recurring job from the current settings. No-op when the
    scheduler is not running (tests, START_BACKGROUND off). ``key`` is accepted for
    callers that name the changed setting; all jobs are refreshed either way."""
    sched = _scheduler
    if sched is None:
        return
    tz = sched.timezone
    now = datetime.now(timezone.utc)

    poll_s = _int(app, "DRIVE_POLL_SECONDS", 10, 2)
    sched.add_job(_call, IntervalTrigger(seconds=poll_s, timezone=tz), args=[app, "drive_poll", _drive_poll, app],
                  id="drive_poll", name="Dock poll", replace_existing=True,
                  next_run_time=now + timedelta(seconds=2),
                  misfire_grace_time=max(INTERVAL_MISFIRE_GRACE, poll_s))

    h, m = _hm(app.config.get("DAILY_SYNC_TIME"), "03:30")
    sched.add_job(_call, CronTrigger(hour=h, minute=m, timezone=tz), args=[app, "daily_sync", daily_sync, app],
                  id="daily_sync", name="Daily sync", replace_existing=True,
                  misfire_grace_time=DAILY_MISFIRE_GRACE)

    if app.config.get("VERIFY_ENABLED", True):
        day = str(app.config.get("VERIFY_DAY") or "sun")
        if day not in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            day = "sun"
        vh, vm = _hm(app.config.get("VERIFY_TIME"), "23:00")
        sched.add_job(_call, CronTrigger(day_of_week=day, hour=vh, minute=vm, timezone=tz),
                      args=[app, "weekly_verify", weekly_verify, app],
                      id="weekly_verify", name="Weekly verify restore", replace_existing=True,
                      misfire_grace_time=DAILY_MISFIRE_GRACE)
    elif sched.get_job("weekly_verify") is not None:
        sched.remove_job("weekly_verify")

    hb_min = _int(app, "KUMA_HEARTBEAT_MINUTES", 5, 1)
    sched.add_job(_call, IntervalTrigger(minutes=hb_min, timezone=tz),
                  args=[app, "kuma_heartbeat", _kuma_heartbeat, app],
                  id="kuma_heartbeat", name="Uptime Kuma heartbeat", replace_existing=True,
                  next_run_time=now + timedelta(seconds=30),
                  misfire_grace_time=max(INTERVAL_MISFIRE_GRACE, hb_min * 60 // 2))

    if app.config.get("SMART_ENABLED", True):
        sh, sm = _hm(app.config.get("SMART_DAILY_TIME"), "06:15")
        sched.add_job(_call, CronTrigger(hour=sh, minute=sm, timezone=tz),
                      args=[app, "smart_daily", smart_daily, app],
                      id="smart_daily", name="Daily SMART reading", replace_existing=True,
                      misfire_grace_time=DAILY_MISFIRE_GRACE)
    elif sched.get_job("smart_daily") is not None:
        sched.remove_job("smart_daily")

    sched.add_job(_call, IntervalTrigger(seconds=USAGE_TICK_SECONDS, timezone=tz),
                  args=[app, "drive_usage", _drive_usage, app],
                  id="drive_usage", name="Sync retries and away check", replace_existing=True,
                  next_run_time=now + timedelta(seconds=45),
                  misfire_grace_time=INTERVAL_MISFIRE_GRACE)

    sched.add_job(_call, IntervalTrigger(seconds=NTFY_CHECK_SECONDS, timezone=tz),
                  args=[app, "ntfy_check", _ntfy_check, app],
                  id="ntfy_check", name="ntfy critical alerts", replace_existing=True,
                  next_run_time=now + timedelta(seconds=50),
                  misfire_grace_time=INTERVAL_MISFIRE_GRACE)

    th, tm = EVENTS_TRIM_TIME
    # retention.prune() runs in this job too (old jobs, their logs, old dock visits).
    sched.add_job(_call, CronTrigger(hour=th, minute=tm, timezone=tz), args=[app, "events_trim", _events_trim, app],
                  id="events_trim", name="Trim event feed", replace_existing=True,
                  misfire_grace_time=DAILY_MISFIRE_GRACE)


def schedule_once(app, run_at: datetime, fn, args=()) -> str:
    """Run ``fn(*args)`` once at ``run_at`` (aware datetime; naive = UTC) inside an app
    context. Returns the APScheduler job id. Raises RuntimeError when the scheduler is not
    running so callers can fall back (drive_manager uses a timer)."""
    sched = _scheduler
    if sched is None or not sched.running:
        raise RuntimeError("scheduler is not running")
    if run_at.tzinfo is None:
        run_at = run_at.replace(tzinfo=timezone.utc)
    name = getattr(fn, "__name__", "task")
    job_id = f"once-{name}-{uuid.uuid4().hex[:8]}"
    sched.add_job(_call, DateTrigger(run_date=run_at), args=[app, name, fn, *list(args)],
                  id=job_id, name=f"One-off {name}", misfire_grace_time=DAILY_MISFIRE_GRACE)
    return job_id


def next_runs() -> dict[str, str | None]:
    """{job id: next run time (ISO 8601 with offset) or None} for the recurring jobs."""
    out: dict[str, str | None] = {jid: None for jid in JOB_IDS}
    sched = _scheduler
    if sched is None:
        return out
    for job in sched.get_jobs():
        if job.id in out:
            nrt = getattr(job, "next_run_time", None)
            out[job.id] = nrt.isoformat() if nrt else None
    return out
